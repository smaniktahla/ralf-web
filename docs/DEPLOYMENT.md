<!-- Author: Ralf -->

# Deployment and serving

## Summary

This repository has **no web UI and no deploy target**. There are no HTML,
CSS, JavaScript, or other frontend assets. There is no Dockerfile, compose
file, hosting manifest, CI workflow, or `package.json`. Nothing here describes
a production host or a public URL.

## What can be served

The only runnable server is the development chat worker in `dev_chat.py`. It is
a JSON HTTP API, not a UI. It uses Python's `wsgiref.simple_server` and binds
only to loopback (`HOST = "127.0.0.1"`). The default port is `8643`, and you can
change it with `--port`.

```sh
RALF_DEV_CHAT_KEY=synthetic-dev-key ~/hermes-agent/.venv/bin/python -B dev_chat.py --model Qwen4-35B-A3B
```

- Endpoint: `POST http://127.0.0.1:8643/api/sessions/<session-id>/chat`
- Requires a separate Hermes Agent installation (`run_agent` importable) and the
  local model endpoint at `http://127.0.0.1:8791/v1`.
- Any other path or method returns HTTP 404. There is no page to open in a
  browser.

`dev_backend.admission_app` is a WSGI application factory for
`POST /atq/tasks`. The repository never serves it on its own. It is meant to be
mounted in an external authenticated backend, which this repository does not
contain.

## Where the UI lives

It is not in this repository. If the Ralf cockpit UI exists, it is hosted
somewhere else, and nothing in this repository says where.
