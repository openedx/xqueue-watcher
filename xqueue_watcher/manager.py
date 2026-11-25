#!/usr/bin/env python
import getpass
import importlib
import inspect
import json
import logging
import logging.config
from pathlib import Path
import signal
import sys
import time

try:
    from codejail import jail_code as _codejail_jail_code
except ImportError:
    _codejail_jail_code = None

from .settings import get_manager_config_values, get_xqueue_servers, MANAGER_CONFIG_DEFAULTS
from .metrics import configure_metrics
from .env_settings import configure_logging


class Manager:
    """
    Manages polling connections to the LMS's XQueue API.
    """
    def __init__(self):
        self.clients = []
        self.log = logging
        self.manager_config = MANAGER_CONFIG_DEFAULTS.copy()
        self.xqueue_servers = {}

    def client_from_config(self, queue_name, watcher_config):
        """
        Return an XQueueClient from the configuration object.

        Queue configs may specify a ``SERVER_REF`` key whose value is the name
        of a server defined in ``xqueue_servers.json``.  When present, the
        referenced server's ``SERVER`` and ``AUTH`` values are used and the
        queue config must not also supply ``SERVER`` or ``AUTH`` directly.
        """
        from . import client

        server_ref = watcher_config.get('SERVER_REF')
        if server_ref is not None:
            if 'SERVER' in watcher_config or 'AUTH' in watcher_config:
                raise ValueError(
                    f"Queue '{queue_name}': 'SERVER_REF' cannot be used together "
                    "with 'SERVER' or 'AUTH'. Remove 'SERVER' and 'AUTH' when "
                    "using a named server reference."
                )
            if server_ref not in self.xqueue_servers:
                known = list(self.xqueue_servers)
                raise ValueError(
                    f"Queue '{queue_name}': unknown SERVER_REF '{server_ref}'. "
                    f"Known server names: {known}"
                )
            server_config = self.xqueue_servers[server_ref]
            xqueue_server = server_config['SERVER']
            xqueue_auth = server_config['AUTH']
        else:
            xqueue_server = watcher_config.get('SERVER', 'http://localhost:18040')
            xqueue_auth = watcher_config.get('AUTH', (None, None))

        klass = getattr(client, watcher_config.get('CLASS', 'XQueueClientThread'))
        watcher = klass(
            queue_name=watcher_config.get('NAME_OVERRIDE', None) or queue_name,
            xqueue_server=xqueue_server,
            xqueue_auth=xqueue_auth,
            http_basic_auth=self.manager_config['HTTP_BASIC_AUTH'],
            requests_timeout=self.manager_config['REQUESTS_TIMEOUT'],
            poll_interval=self.manager_config['POLL_INTERVAL'],
            login_poll_interval=self.manager_config['LOGIN_POLL_INTERVAL'],
        )

        for handler_config in watcher_config.get('HANDLERS', []):

            handler_name = handler_config['HANDLER']
            mod_name, classname = handler_name.rsplit('.', 1)
            module = importlib.import_module(mod_name)

            kw = handler_config.get('KWARGS', {})

            # codejail configuration per handler
            codejail_config = handler_config.get("CODEJAIL", None)
            if codejail_config:
                kw['codejail_python'] = self.enable_codejail(codejail_config)
            try:
                handler = getattr(module, classname)
            except AttributeError:
                if classname == 'urlencode' and mod_name == 'urllib':
                    module = importlib.import_module('urllib.parse')
                    handler = getattr(module, classname)
            if kw or inspect.isclass(handler):
                # handler could be a function or a class
                handler = handler(**kw)
            watcher.add_handler(handler)
        return watcher

    def configure(self, configuration):
        """
        Configure XQueue clients.
        """
        for queue_name, config in configuration.items():
            for i in range(config.get('CONNECTIONS', 1)):
                watcher = self.client_from_config(queue_name, config)
                self.clients.append(watcher)

    def configure_from_directory(self, directory):
        """
        Load configuration files from the config_root
        and one or more queue configurations from a conf.d
        directory relative to the config_root
        """
        directory = Path(directory)

        log_config = directory / 'logging.json'
        if log_config.exists():
            with open(log_config) as config:
                logging.config.dictConfig(json.load(config))
        else:
            configure_logging()
        self.log = logging.getLogger('xqueue_watcher.manager')

        configure_metrics()

        app_config_path = directory / 'xqwatcher.json'
        self.manager_config = get_manager_config_values(app_config_path)

        servers_config_path = directory / 'xqueue_servers.json'
        self.xqueue_servers = get_xqueue_servers(servers_config_path)

        confd = directory / 'conf.d'
        for watcher in sorted(confd.glob('*.json')):
            with open(watcher) as queue_config:
                self.configure(json.load(queue_config))

    def enable_codejail(self, codejail_config):
        """
        Enable codejail for the process (legacy AppArmor-based sandbox).
        codejail_config is a dict like this:
        {
            "name": "python",
            "bin_path": "/path/to/python",
            "user": "sandbox_username",
            "limits": {
                "CPU": 1,
                ...
            }
        }
        limits are optional
        user defaults to the current user
        """
        if _codejail_jail_code is None:
            raise RuntimeError(
                "codejail is not installed. Cannot configure AppArmor-based sandboxing. "
                "Use ContainerGrader for containerized deployments."
            )
        name = codejail_config["name"]
        bin_path = codejail_config['bin_path']
        user = codejail_config.get('user', getpass.getuser())
        _codejail_jail_code.configure(name, bin_path, user=user)
        limits = codejail_config.get("limits", {})
        for limit_name, value in limits.items():
            _codejail_jail_code.set_limit(limit_name, value)
        self.log.info("configured codejail -> %s %s %s", name, bin_path, user)
        return name

    def start(self):
        """
        Start XQueue client threads (or processes).
        """
        for c in self.clients:
            self.log.info('Starting %r', c)
            c.start()

    def wait(self):
        """
        Monitor clients.
        """
        if not self.clients:
            return
        signal.signal(signal.SIGTERM, self.shutdown)
        while 1:
            for client in self.clients:
                if not client.is_alive():
                    self.log.error('Client died -> %r',
                                   client.queue_name)
                    self.shutdown()
                try:
                    time.sleep(self.manager_config['POLL_TIME'])
                except KeyboardInterrupt:  # pragma: no cover
                    self.shutdown()

    def shutdown(self, *args):
        """
        Cleanly shutdown all clients.
        """
        self.log.info('shutting down')
        while self.clients:
            client = self.clients.pop()
            client.shutdown()
            if client.processing:
                try:
                    client.join()
                except RuntimeError:
                    self.log.exception("joining")
                    sys.exit(9)
            self.log.info('%r done', client)
        self.log.info('done')
        sys.exit()


def main(args=None):
    import argparse
    parser = argparse.ArgumentParser(prog="xqueue_watcher", description="Run grader from settings")
    parser.add_argument('-d', '--config_root', required=True,
                        help='Configuration root from which to load general '
                             'watcher configuration. Queue configuration '
                             'is loaded from a conf.d directory relative to '
                             'the root')
    args = parser.parse_args(args)

    manager = Manager()
    manager.configure_from_directory(args.config_root)

    if not manager.clients:
        print("No xqueue watchers configured")
    manager.start()
    manager.wait()
    return 0
