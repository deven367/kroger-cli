"""Minimal async stand-ins for Playwright's Page/Context (no browser, no network)."""


class FakeTimeout(Exception):
    pass


class FakeKeyboard:
    def __init__(self):
        self.pressed = []

    async def press(self, key):
        self.pressed.append(key)


class FakeRequest:
    def __init__(self, url, method="GET", post_data=None, headers=None):
        self.url = url
        self.method = method
        self.post_data = post_data
        self.headers = headers or {}


class FakeResponse:
    def __init__(self, url, data=None, *, status=200, content_type="application/json", request=None):
        self.url = url
        self.status = status
        self.headers = {"content-type": content_type}
        self.request = request or FakeRequest(url)
        self._data = data

    async def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


class FakePage:
    def __init__(self, *, redirect, html="", present=(), on_submit=None, on_goto=None, evaluate_handler=None):
        self.url = "about:blank"
        self.on_goto = on_goto  # callable(page, url), runs after navigation
        self.evaluate_handler = evaluate_handler  # callable(script, arg) -> result
        self.listeners = {}
        self.evaluations = []
        self.keyboard = FakeKeyboard()
        self.redirect = redirect  # callable(url) -> landing url
        self.html = html
        self.present = set(present)
        self.on_submit = on_submit
        self.filled = {}
        self.clicked = []
        self.visited = []
        self.closed = False
        self.evaluate_result = None

    async def goto(self, url, **kwargs):
        self.visited.append(url)
        self.url = self.redirect(url)
        if self.on_goto:
            self.on_goto(self, url)

    def on(self, event, callback):
        self.listeners.setdefault(event, []).append(callback)

    def emit(self, event, payload):
        for callback in self.listeners.get(event, []):
            callback(payload)

    async def query_selector(self, selector):
        return object() if selector in self.present else None

    async def wait_for_selector(self, selector, timeout=None):
        if selector not in self.present:
            raise FakeTimeout(selector)

    async def fill(self, selector, value):
        self.filled[selector] = value

    async def click(self, selector, **kwargs):
        self.clicked.append(selector)
        if selector == "#continue" and self.on_submit:
            self.on_submit(self)

    async def wait_for_timeout(self, ms):
        return None

    async def content(self):
        return self.html

    async def evaluate(self, script, arg=None):
        self.evaluations.append((script, arg))
        if self.evaluate_handler is not None:
            return self.evaluate_handler(script, arg)
        if isinstance(self.evaluate_result, Exception):
            raise self.evaluate_result
        return self.evaluate_result

    async def close(self):
        self.closed = True


class FakeContext:
    def __init__(self):
        self.cookies = []
        self.closed = False

    async def add_cookies(self, cookies):
        self.cookies.extend(cookies)

    async def clear_cookies(self):
        self.cookies.clear()

    async def storage_state(self):
        return {"cookies": [{"name": "sess", "value": "new", "domain": ".kroger.com", "path": "/",
                             "expires": -1}], "origins": []}

    async def close(self):
        self.closed = True
