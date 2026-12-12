"""WSGI entry point: gunicorn webapp.wsgi:app  (run from drishti-demo/, ONE worker: see webapp/jobs.py)."""

from webapp import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000, debug=False, threaded=True)
