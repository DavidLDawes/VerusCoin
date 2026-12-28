#!/usr/bin/env python3
# Copyright (c) 2026 The Verus developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .
"""Functional smoke test for "verusd -regtest". Needs only Python 3 and a built verusd.

    qa/regtest/regtest_smoke.py [--verusd src/verusd] [--keep]

It runs private nodes on 127.0.0.1 in a temporary directory and never contacts another host.
Use Node and the helpers below as the starting point for further tests.
"""
import argparse
import base64
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time


class RPCError(Exception):
    pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(condition, what, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return
        time.sleep(0.25)
    raise AssertionError("timed out waiting for " + what)


class Node:
    def __init__(self, verusd, root, name):
        self.verusd = verusd
        self.dir = os.path.join(root, name)
        self.port, self.rpcport = free_port(), free_port()
        self.process = None
        os.mkdir(self.dir)

    def start(self, *extra):
        self.output = open(os.path.join(self.dir, "output.log"), "a")
        self.process = subprocess.Popen(
            [self.verusd, "-regtest", "-datadir=" + self.dir, "-rpcport=%d" % self.rpcport,
             "-bind=127.0.0.1:%d" % self.port, "-rpcuser=test", "-rpcpassword=test", "-listenonion=0",
             "-checkblockindex=1", "-checkmempool=1", *extra],
            stdout=self.output, stderr=subprocess.STDOUT)

        def ready():
            if self.process.poll() is not None:
                raise AssertionError("verusd exited with code %d, see %s" % (self.process.returncode, self.dir))
            try:
                self.getblockcount()
                return True
            except (OSError, RPCError):     # not listening yet, or still warming up
                return False
        wait_until(ready, "verusd to start", 180)

    def stop(self):
        if self.process and self.process.poll() is None:
            self.call("stop")
        if self.process:
            code = self.process.wait(timeout=120)
            assert code == 0, "verusd exited with code %d" % code
            self.output.close()
            self.process = None

    def kill(self):
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()

    def call(self, method, *params):
        connection = http.client.HTTPConnection("127.0.0.1", self.rpcport, timeout=600)
        try:
            connection.request("POST", "/", json.dumps({"method": method, "params": params, "id": 1}),
                               {"Authorization": "Basic " + base64.b64encode(b"test:test").decode()})
            reply = json.loads(connection.getresponse().read())
        finally:
            connection.close()
        if reply["error"]:
            raise RPCError("%s: %s" % (method, reply["error"]["message"]))
        return reply["result"]

    def __getattr__(self, method):
        return lambda *params: self.call(method, *params)


def connect(a, b):
    a.addnode("127.0.0.1:%d" % b.port, "onetry")
    wait_until(lambda: a.getconnectioncount() and b.getconnectioncount(), "nodes to connect")


def sync(*nodes):
    wait_until(lambda: len({n.getbestblockhash() for n in nodes}) == 1, "nodes to agree on the tip", 120)


def expect_refusal(verusd, root, message, *args):
    # -connect keeps the node away from public peers if it starts anyway
    result = subprocess.run([verusd, "-datadir=" + root, "-connect=127.0.0.1:1", *args], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    assert result.returncode != 0 and message in result.stdout.decode(errors="replace"), result.stdout


def test_isolation(verusd, root, a):
    """-regtest must never run a public chain or share its data."""
    info = a.getblockchaininfo()
    assert info["chain"] == "regtest" and info["name"] == "VRSCTEST", info
    assert os.path.isdir(os.path.join(a.dir, "regtest", "blocks"))
    assert not os.path.exists(os.path.join(a.dir, "blocks"))

    other = os.path.join(root, "refused")
    os.mkdir(other)
    expect_refusal(verusd, other, "-regtest only supports", "-regtest", "-chain=VRSC")
    expect_refusal(verusd, other, "cannot be used with -bootstrap", "-regtest", "-bootstrap")
    with open(os.path.join(other, "VRSC.conf"), "w") as conf:
        conf.write("regtest=1\n")
    expect_refusal(verusd, other, "must be set on the command line")


def test_generate(a):
    """Blocks connect across the height activations of VRSCTEST at 50 and 100, and coinbases mature."""
    hashes = a.generate(110)
    assert len(hashes) == 110 and a.getblockcount() == 110 and a.getbestblockhash() == hashes[-1]
    assert a.getbalance() > 0
    assert a.verifychain(4, 0)


def test_sync_and_send(a, b):
    connect(a, b)
    sync(a, b)
    txid = a.sendtoaddress(b.getnewaddress(), 12.5)
    wait_until(lambda: txid in b.getrawmempool(), "the transaction to relay")
    b.generate(1)
    sync(a, b)
    assert a.gettransaction(txid)["confirmations"] == 1
    assert b.getreceivedbyaddress(b.gettransaction(txid)["details"][0]["address"]) == 12.5


def test_reorg(a, b):
    """The node on the shorter branch switches to the longer one, and both agree on the chain state."""
    for peer in a.getpeerinfo():
        a.disconnectnode(peer["addr"])
    wait_until(lambda: not a.getconnectioncount() and not b.getconnectioncount(), "nodes to disconnect")
    fork = a.getblockcount()
    stale = b.generate(2)[-1]
    best = a.generate(4)[-1]
    connect(a, b)
    wait_until(lambda: b.getbestblockhash() == best, "the reorganization")
    assert b.getblockcount() == fork + 4 and b.getblock(stale)["confirmations"] == -1
    assert a.gettxoutsetinfo()["hash_serialized"] == b.gettxoutsetinfo()["hash_serialized"]
    assert b.verifychain(4, 0)


def test_stake(a, b):
    """One staked block is created and accepted by the other node."""
    # outputs can stake after 150 blocks, and test_sync_and_send spent the large one from block 1
    a.generate(max(0, 280 - a.getblockcount()))
    sync(a, b)
    height = a.getblockcount()
    a.setgenerate(True, 0)
    # the staker only tries once for each new tip
    for _ in range(40):
        time.sleep(2)
        if a.getblockcount() == height:
            a.generate(1)
            height += 1
        elif a.getblock(str(height + 1))["validationtype"] == "stake":
            break
    else:
        raise AssertionError("no block was staked")
    a.setgenerate(False)
    sync(a, b)


def test_mocktime(a):
    """Blocks can be generated while the clock is stopped, and take their time from it."""
    now = max(int(time.time()), a.getblock(a.getbestblockhash())["time"]) + 5
    a.setmocktime(now)
    times = [a.getblock(h)["time"] for h in a.generate(30)]
    assert times[0] == now and now < times[-1] <= now + 30, times
    try:
        a.generate(400)
        raise AssertionError("generated blocks too far ahead of the clock")
    except RPCError as e:
        assert "Advance it with setmocktime" in str(e), e
    a.setmocktime(times[-1] + 600)
    a.generate(1)


def test_restart(a):
    tip, balance = a.getbestblockhash(), a.getbalance()
    a_time = a.getblock(tip)["time"]
    a.stop()
    # test_mocktime left blocks that are ahead of the real clock
    a.start("-mocktime=%d" % a_time)
    assert a.getbestblockhash() == tip and a.getbalance() == balance
    a.generate(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    default = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src", "verusd")
    parser.add_argument("--verusd", default=os.path.normpath(default))
    parser.add_argument("--keep", action="store_true", help="keep the data directories")
    args = parser.parse_args()
    verusd = os.path.abspath(args.verusd)

    root = tempfile.mkdtemp(prefix="verus-regtest-")
    a, b = Node(verusd, root, "a"), Node(verusd, root, "b")
    passed = False
    try:
        a.start()
        b.start()
        for test, params in ((test_isolation, (verusd, root, a)), (test_generate, (a,)), (test_sync_and_send, (a, b)),
                             (test_reorg, (a, b)), (test_stake, (a, b)), (test_mocktime, (a,)),
                             (test_restart, (a,))):
            started = time.time()
            test(*params)
            print("PASS %-20s %5.1f s" % (test.__name__, time.time() - started), flush=True)
        a.stop()
        b.stop()
        passed = True
    finally:
        a.kill()
        b.kill()
        if passed and not args.keep:
            shutil.rmtree(root)
        else:
            print("Data directories: " + root, file=sys.stderr)


if __name__ == "__main__":
    main()
