"""Serve the web UI with waitress, a production WSGI server, instead of
Flask's development server (which says not to use it for anything shared).

Waitress runs each request in one of a fixed number of threads. A job page
holds one while it follows a log (each stream closes after 5 minutes and the
browser reconnects; see logstream.py), so there are more threads than
waitress's default of 4.
"""
DEFAULT_THREADS = 16
MIN_THREADS = 4


def make_server(app, host: str, port: int, threads: int = DEFAULT_THREADS):
    """Bind the address and return the server, ready to ``run()``.

    Binding here, before anything is printed, means a port that's taken fails
    straight away with OSError.
    """
    from waitress import create_server

    return create_server(
        app,
        host=host,
        port=port,
        threads=threads,
        ident="ravel",  # the Server header, instead of "waitress"
        # Responses go out as they're written (waitress's default), so log
        # stream events aren't held back; a quiet stream's 15-second
        # heartbeat keeps it inside the 120-second idle limit.
        channel_timeout=120,
    )
