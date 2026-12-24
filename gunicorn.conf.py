"""Gunicorn as start.sh runs it. The numbers fit half a processor and 512 MB; WEB_CONCURRENCY and WEB_THREADS scale it up."""
import os

chdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend")
wsgi_app = "app:app"
bind = f"0.0.0.0:{os.environ.get('PORT') or 8000}"

# One process: a second one costs about 100 MB, and half a processor can't keep even one busy. Threads, because requests
# mostly wait for PostgreSQL or OpenAI, and every open chat reply holds one. With more processors: one process for each.
workers = int(os.environ.get("WEB_CONCURRENCY") or 1)
worker_class = "gthread"
threads = int(os.environ.get("WEB_THREADS") or 12)

timeout = 60                    # a process that shows no sign of life is replaced (a slow request is one)
graceful_timeout = 25           # when it stops, what has been started may finish. Hosts wait about 30 seconds
keepalive = 75                  # longer than a proxy in front keeps a connection, or it runs into a closed one now and then
worker_tmp_dir = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None       # the sign of life must not wait for a disk
control_socket_disable = True

accesslog = None                # the address of a password reset is a key to the account, and it would be in there
