"""Run the PHP fixture on two owned, offline Docker Desktop containers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parent
WORDPRESS = "docker.io/library/wordpress@sha256:5d2c212561c4b5442ebc4d98933a9cbadcf3dee8888ed3fd9ed44667c27cc905"
MARIADB = "docker.io/library/mariadb@sha256:d769e37960821dfdcf096954f6e7ac89f747e116c1bba98e48edd265dfc7deae"
WOO_SHA256 = "3b1bbe109a0ab653863a6c8b4ccbdf75c519fd5ebf51151c54b8ca37b325f242"
LABEL = "org.openai.juicer.stock-race"
PHP = ("php", "/tmp/stock-race.php")
DOCKER = Path(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe")
LOCKDOWN = (
    "define('WP_HTTP_BLOCK_EXTERNAL',true);"
    "define('DISABLE_WP_CRON',true);"
    "define('AUTOMATIC_UPDATER_DISABLED',true);"
    "define('DISALLOW_FILE_MODS',true);"
)


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


class Worker:
    def __init__(self, process, fault_log, check_host):
        self.process = process
        self.fault_log = fault_log
        self.check_host = check_host
        self.events = queue.Queue()
        self.reader = threading.Thread(target=self.read_events, daemon=True)
        self.reader.start()

    def read_events(self):
        for frame in self.process.stdout:
            self.events.put(frame.decode("utf-8", errors="replace"))
        self.events.put(None)

    def event(self, name, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.check_host()
            try:
                line = self.events.get(timeout=.25)
            except queue.Empty:
                continue
            if line is None:
                raise RuntimeError(f"Worker ended before {name}: {self.fault_log.read_text()[-200:]}")
            message = json.loads(line)
            require(message["event"] == name, f"Expected {name}, got {message}")
            return message
        raise TimeoutError(f"Worker did not reach {name}")

    def finish(self, expected):
        end = time.monotonic() + 10
        while self.process.poll() is None and time.monotonic() < end:
            self.check_host()
            time.sleep(.2)
        require(self.process.poll() == expected,
                f"Worker expected exit {expected}, got {self.process.poll()}")
        self.reader.join(timeout=3)
        require(self.events.get(timeout=1) is None, "Unexpected additional worker output")


class Runtime:
    def __init__(self, scratch, check_host):
        self.token = "b13-stock-race-" + secrets.token_hex(6)
        self.scratch = scratch
        self.check_host = check_host
        self.network = self.token + "-net"
        self.db_name = self.token + "-db"
        self.app_name = self.token + "-wp"
        self.owned = []
        self.workers = []
        self.environment = {
            key: value for key, value in os.environ.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT"}
        }
        for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "DOCKER_CONFIG"):
            path = scratch / key.lower()
            path.mkdir()
            self.environment[key] = str(path)
        self.environment["PATH"] = str(DOCKER.parent) + r";C:\Windows\System32"
        self.command = [str(DOCKER), "--host", "npipe:////./pipe/dockerDesktopLinuxEngine"]

    def call(self, *args, payload=None, timeout=45, expected=0, cleanup=False):
        if not cleanup:
            self.check_host()
        process = subprocess.Popen(
            [*self.command, *args], env=self.environment, cwd=self.scratch,
            stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        end = time.monotonic() + timeout
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(payload, timeout=.65)
                    break
                except subprocess.TimeoutExpired:
                    payload = None
                    if not cleanup:
                        self.check_host()
                    if time.monotonic() >= end:
                        raise TimeoutError(f"Docker {args[0]} timed out")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        if expected is not None:
            require(process.returncode == expected,
                    f"Docker {args[0]} exit {process.returncode}: "
                    f"{stdout[-300:].decode(errors='replace')} {stderr[-300:].decode(errors='replace')}")
        return process.returncode, stdout.decode("utf-8", errors="replace")

    def put(self, destination, source):
        self.call("exec", "-i", self.app_name, "sh", "-ceu", 'cat > "$1"',
                  "fixture-path", destination, payload=source, timeout=60)

    def wait(self, port_probe, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.call(*port_probe, expected=None)[0] == 0:
                return
            time.sleep(.45)
        raise TimeoutError("Fixture boot did not finish")

    def start(self, plugin):
        self.call("image", "inspect", WORDPRESS)
        self.call("image", "inspect", MARIADB)
        _, net = self.call("network", "create", "--internal", "--label", f"{LABEL}={self.token}", self.network)
        self.owned.append(("network", net.strip()))
        app_key = secrets.token_urlsafe(24)
        db_key = secrets.token_urlsafe(24)
        common = ["--pull=never", "--label", f"{LABEL}={self.token}", "--network", self.network,
                  "--pids-limit", "120", "--security-opt", "no-new-privileges"]
        _, db = self.call(
            "run", "-d", *common, "--name", self.db_name, "--network-alias", "db",
            "--cpus", "0.75", "--memory", "1024m", "--memory-swap", "1024m",
            "--tmpfs", "/var/lib/mysql:rw,nosuid,nodev,size=536870912",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=134217728",
            "-e", "MARIADB_DATABASE=inventory_fixture", "-e", "MARIADB_USER=fixture_app",
            "-e", f"MARIADB_PASSWORD={app_key}", "-e", f"MARIADB_ROOT_PASSWORD={db_key}", MARIADB,
        )
        self.owned.append(("container", db.strip()))
        _, app = self.call(
            "run", "-d", *common, "--name", self.app_name,
            "--cpus", "1.5", "--memory", "1536m", "--memory-swap", "1536m",
            "--tmpfs", "/var/www/html:rw,nosuid,nodev,size=536870912",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=134217728",
            "-e", "WORDPRESS_DB_HOST=db", "-e", "WORDPRESS_DB_NAME=inventory_fixture",
            "-e", "WORDPRESS_DB_USER=fixture_app", "-e", f"WORDPRESS_DB_PASSWORD={app_key}",
            "-e", "WORDPRESS_CONFIG_EXTRA=" + LOCKDOWN, WORDPRESS,
        )
        self.owned.append(("container", app.strip()))
        self.isolation = self.confirm_isolation()
        self.wait(("exec", self.db_name, "mariadb-admin", "--protocol=tcp", "--host=127.0.0.1", "ping"), 65)
        self.wait(("exec", self.app_name, "test", "-f", "/var/www/html/wp-config.php"), 65)
        self.call("exec", self.app_name, "touch", "/tmp/b13-owned")
        self.put("/tmp/stock-race.php", (ROOT / "stock-race.php").read_bytes())
        for name in ("catalog.json", "sale.json", "supplier.csv"):
            self.put("/tmp/" + name, (ROOT / "fixtures" / name).read_bytes())
        source = (ROOT / "fixtures/supplier.csv").read_bytes()
        require(source.count(b",40,46") == 1, "Conflicting replay fixture needs one modified field")
        self.put("/tmp/supplier-conflict.csv", source.replace(b",40,46", b",40,47"))
        self.put("/tmp/woocommerce.zip", plugin.read_bytes())
        self.call("exec", self.app_name, "php", "-l", PHP[1])
        self.call("exec", self.app_name, "php", "-r",
                  "$z=new ZipArchive(); if($z->open('/tmp/woocommerce.zip')!==true || "
                  "!$z->extractTo('/var/www/html/wp-content/plugins'))exit(2);", timeout=90)
        require(self.php("install")["status"] == "installed", "WordPress setup failed")
        require(self.php("activate")["status"] == "activated", "WooCommerce setup failed")
        require(self.php("seed")["status"] == "seeded", "Catalog setup failed")

    def confirm_isolation(self):
        _, source = self.call("network", "inspect", self.network)
        net, = json.loads(source)
        require(net["Internal"] and net["Labels"][LABEL] == self.token, "Expected an owned internal network")
        _, source = self.call("container", "inspect", self.db_name, self.app_name)
        summary = []
        for state in json.loads(source):
            conf = state["HostConfig"]
            require(state["Config"]["Labels"][LABEL] == self.token
                    and set(state["NetworkSettings"]["Networks"]) == {self.network}
                    and not conf["Privileged"] and not conf["Binds"] and not conf["PortBindings"]
                    and not conf.get("DeviceRequests")
                    and all(m["Type"] == "tmpfs" for m in state["Mounts"]),
                    "Unexpected container isolation or ownership")
            summary.append({"memory_mib": conf["Memory"] // 1024**2, "cpus": conf["NanoCpus"] / 1e9})
        return {"internal_docker_network": True, "published_ports": 0, "writable_host_mounts": 0,
                "caps": summary}

    def php(self, operation, mode="", expected=0):
        _, output = self.call("exec", self.app_name, *PHP, operation, mode, expected=expected, timeout=65)
        message = json.loads(output)
        if expected:
            require(message["event"] == "error", "Expected fixture rejection")
            return message["reason"]
        require(message["event"] == "result", "Missing fixture result")
        return message["data"]

    def launch(self, operation):
        error = self.scratch / f"{operation}-worker.stderr"
        with error.open("wb") as output:
            worker = Worker(subprocess.Popen(
                [*self.command, "exec", self.app_name, *PHP, operation, "overlap"],
                cwd=self.scratch, env=self.environment, stdout=subprocess.PIPE,
                stderr=output, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
            ), error, self.check_host)
        self.workers.append(worker)
        return worker

    def wait_for_stock_lock(self, waiter, blocker):
        require(type(waiter) is int and type(blocker) is int and waiter > 0 and blocker > 0,
                "Invalid fixture database connection IDs")
        query = (
            "SELECT w.requesting_trx_id,w.blocking_trx_id,l.lock_table,l.lock_index,l.lock_data,r.trx_query "
            "FROM information_schema.INNODB_LOCK_WAITS w "
            "JOIN information_schema.INNODB_TRX r ON r.trx_id=w.requesting_trx_id "
            "JOIN information_schema.INNODB_TRX b ON b.trx_id=w.blocking_trx_id "
            "JOIN information_schema.INNODB_LOCKS l ON l.lock_id=w.requested_lock_id "
            f"WHERE r.trx_mysql_thread_id={waiter} AND b.trx_mysql_thread_id={blocker}"
        )
        end = time.monotonic() + 15
        while time.monotonic() < end:
            _, value = self.call(
                "exec", self.db_name, "sh", "-ceu",
                'export MYSQL_PWD="$MARIADB_ROOT_PASSWORD"; exec mariadb -uroot --batch --skip-column-names -e "$1"',
                "fixture-query", query, timeout=5,
            )
            if value.strip():
                parts = value.strip().split("\t", 5)
                require(len(parts) == 6, "MariaDB did not report one identified stock wait")
                return dict(zip(("waiter_tx", "blocker_tx", "table", "index", "record", "statement"), parts))
            time.sleep(.35)
        raise TimeoutError("No database stock-row wait appeared between the two fixture connections")

    def release(self):
        self.call("exec", self.app_name, "touch", "/tmp/b13-release")

    def interrupt(self, pid):
        require(type(pid) is int and pid > 1, "Refused non-worker PID")
        # Match all arguments before signalling one process inside the owned container.
        script = 'actual=$(tr "\\000" " " <"/proc/$1/cmdline"); test "$actual" = "php /tmp/stock-race.php apply overlap "; kill -KILL "$1"'
        self.call("exec", self.app_name, "sh", "-ceu", script, "fixture-worker", str(pid))

    def peak_memory_bytes(self):
        result = {}
        for name, role in ((self.db_name, "mariadb"), (self.app_name, "wordpress")):
            status, output = self.call("exec", name, "cat", "/sys/fs/cgroup/memory.peak", expected=None)
            result[role] = int(output.strip()) if status == 0 and output.strip().isdigit() else None
        return result

    def close(self):
        failures = []
        for kind, identifier in reversed(self.owned):
            label = "{{json .Config.Labels}}" if kind == "container" else "{{json .Labels}}"
            state, props = self.call(kind, "inspect", "--format", label, identifier,
                                     expected=None, cleanup=True, timeout=8)
            if state == 0 and json.loads(props).get(LABEL) == self.token:
                args = ("rm", "-f", "-v", identifier) if kind == "container" else ("network", "rm", identifier)
                if self.call(*args, expected=None, cleanup=True, timeout=12)[0] != 0:
                    failures.append(kind)
            elif state == 0:
                failures.append(f"unexpected {kind} ownership")
        for worker in self.workers:
            if worker.process.poll() is None:
                worker.process.kill()
                worker.process.wait(timeout=6)
        for args in (("ps", "-aq"), ("network", "ls", "-q"), ("volume", "ls", "-q")):
            code, matches = self.call(*args, "--filter", f"label={LABEL}={self.token}",
                                      cleanup=True, expected=None, timeout=10)
            if code != 0 or matches.strip():
                failures.append("remaining " + args[0])
        require(not failures, "Cleanup could not verify retirement: " + ", ".join(failures))
        return True
