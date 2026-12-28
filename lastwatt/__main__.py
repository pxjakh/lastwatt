"""Start the hub: python -m lastwatt, then open the printed address."""
import ipaddress
import os
import sys


def _loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def main():
    import uvicorn

    from .api import DEFAULT_PIN, create_app, demo_wanted
    from .eventlog import CorruptLog

    host, text = os.environ.get("HOST") or "127.0.0.1", os.environ.get("PORT") or "8000"
    if not text.isdigit() or not 0 < int(text) < 65536:
        sys.exit(f"PORT must be a number from 1 to 65535, not {text!r}.")
    demo = demo_wanted()
    if not demo and not _loopback(host) and (os.environ.get("LASTWATT_PIN") or DEFAULT_PIN) == DEFAULT_PIN:
        sys.exit(f"HOST is {host}, so other machines could sign in with the default PIN. "
                 "Set LASTWATT_PIN to a PIN of your own and start again.")
    try:
        app = create_app()
    except CorruptLog as err:
        sys.exit(str(err))
    shown = f"[{host}]" if ":" in host else host
    print(f"LastWatt is running at http://{shown}:{text}  ({'public demo' if demo else 'name: coordinator'})", flush=True)

    class Server(uvicorn.Server):
        async def shutdown(self, sockets=None):
            app.state.stream.end()
            await super().shutdown(sockets)

    # Without proxy_headers=False a client could fake its address and dodge the PIN limit.
    Server(uvicorn.Config(app, host=host, port=int(text), log_level="warning", timeout_graceful_shutdown=2,
                          proxy_headers=False)).run()

if __name__ == "__main__":        # the solver process imports this module again and must not start a second hub
    main()
