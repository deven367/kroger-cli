"""Minimal async stand-ins for Playwright's Page/Context (no browser, no network)."""


class FakeTimeout(Exception):
    pass


class FakePage:
    def __init__(self, *, redirect, html="", present=(), on_submit=None):
        self.url = "about:blank"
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

    async def evaluate(self, script):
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

    async def storage_state(self):
        return {"cookies": [{"name": "sess", "value": "new", "domain": ".kroger.com", "path": "/",
                             "expires": -1}], "origins": []}

    async def close(self):
        self.closed = True
