"""Run admin-supplied CAPTCHA check functions in an isolated QuickJS context.

The previous implementation used js2py, which exposes the host Python runtime
(`pyimport os`, plus known sandbox escapes such as CVE-2024-28397), so anyone
who could submit a check function got code execution as the server user.

QuickJS contexts created by the `quickjs` package have no access to the host:
no filesystem, no network, no process, no Python objects. Only plain data
(the HTTP response) is copied in, and only a JSON string is copied out.
"""
import json

import quickjs

TIME_LIMIT_SECONDS = 0.2
MEMORY_LIMIT_BYTES = 32 * 1024 * 1024
MAX_FUNCTION_LENGTH = 64 * 1024


class JsCompileError(Exception):
    pass


class JsRuntimeError(Exception):
    pass


class JsTimeoutError(Exception):
    pass


# The response object mimics the parts of tornado's HTTPResponse that check
# functions use, e.g. `HTTPResponse.code` and `HTTPResponse.body.decode("utf8")`.
_WRAPPER = """
(function () {
    var __data = JSON.parse(%(data)s);
    var __text = __data.body;
    var HTTPResponse = {
        code: __data.code,
        reason: __data.reason,
        headers: __data.headers,
        effective_url: __data.effective_url,
        body: {
            decode: function () { return __text; },
            toString: function () { return __text; }
        }
    };
    var __func = (
%(func)s
    );
    if (typeof __func !== "function") {
        return JSON.stringify({kind: "not_function"});
    }
    var __ret = __func(HTTPResponse);
    if (__ret === true) {
        return JSON.stringify({kind: "true"});
    }
    if (typeof __ret === "string") {
        return JSON.stringify({kind: "string", value: __ret});
    }
    return JSON.stringify({kind: "other"});
})()
"""


def _response_to_data(response):
    if response is None:
        return {"code": 0, "reason": "", "headers": {}, "effective_url": "", "body": ""}
    body = getattr(response, "body", b"") or b""
    if isinstance(body, bytes):
        body = body.decode("utf8", errors="replace")
    headers = {}
    raw_headers = getattr(response, "headers", None)
    if raw_headers is not None:
        try:
            headers = {k: v for k, v in raw_headers.get_all()}
        except AttributeError:
            headers = dict(raw_headers)
    return {
        "code": getattr(response, "code", 0),
        "reason": getattr(response, "reason", "") or "",
        "headers": headers,
        "effective_url": getattr(response, "effective_url", "") or "",
        "body": body,
    }


def run_check_function(func_src, response, time_limit=TIME_LIMIT_SECONDS):
    """Return True, an error string, or raise Js*Error / ValueError."""
    if not isinstance(func_src, str):
        raise JsCompileError("Check function must be a string.")
    if len(func_src) > MAX_FUNCTION_LENGTH:
        raise JsCompileError("Check function is too long.")
    data_literal = json.dumps(json.dumps(_response_to_data(response)))
    script = _WRAPPER % {"data": data_literal, "func": func_src}

    ctx = quickjs.Context()
    ctx.set_time_limit(time_limit)
    ctx.set_memory_limit(MEMORY_LIMIT_BYTES)
    try:
        raw = ctx.eval(script)
    except quickjs.JSException as e:
        msg = str(e)
        if "interrupted" in msg:
            raise JsTimeoutError("Maximum execution time exceeded in your response_check_function.")
        if msg.startswith("SyntaxError"):
            raise JsCompileError(msg)
        raise JsRuntimeError(msg)

    if not isinstance(raw, str):
        raise ValueError("Your function must return true(success) or string(error_msg).")
    result = json.loads(raw)
    if result.get("kind") == "true":
        return True
    if result.get("kind") == "string":
        return result.get("value", "")
    if result.get("kind") == "not_function":
        raise JsCompileError("Check function must be a JavaScript function expression.")
    raise ValueError("Your function must return true(success) or string(error_msg).")
