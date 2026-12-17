import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const page = readFileSync(
    new URL("../image/static_content/index.html", import.meta.url),
    "utf8",
);
const script = page.match(/<script>([\s\S]*?)<\/script>/)[1];

function render(search = "", origin = "http://localhost:8080") {
    const elements = Object.fromEntries(
        ["chat", "vnc", "toggleViewOnly", "sessionError"].map(id => [
            id,
            {
                hidden: true,
                addEventListener(_name, listener) {
                    this.click = listener;
                },
            },
        ]),
    );
    runInNewContext(script, {
        URL,
        URLSearchParams,
        window: { location: { search, origin } },
        document: { getElementById: id => elements[id] },
    });
    return elements;
}

test("existing single-container URLs retain their default ports", () => {
    const elements = render();
    assert.equal(elements.chat.src, "http://localhost:8501/");
    assert.equal(new URL(elements.vnc.src).port, "6080");
});

test("each combined view and its control toggle retain the assigned ports", () => {
    const first = render("?streamlit_port=18501&vnc_port=16080");
    const second = render("?streamlit_port=28501&vnc_port=26080");
    assert.deepEqual(
        [first.chat.src, second.chat.src],
        ["http://localhost:18501/", "http://localhost:28501/"],
    );
    first.toggleViewOnly.click();
    const desktop = new URL(first.vnc.src);
    assert.deepEqual(
        [desktop.port, desktop.searchParams.get("view_only")],
        ["16080", "0"],
    );
    assert.equal(new URL(second.vnc.src).searchParams.get("view_only"), "1");
});

test("invalid session ports do not fall back to another desktop", () => {
    for (const value of ["", "0", "-1", "65536", "6080/path", "example.com"]) {
        const elements = render(`?vnc_port=${encodeURIComponent(value)}`);
        assert.deepEqual(
            [elements.chat.src, elements.vnc.src, elements.sessionError.hidden],
            [undefined, undefined, false],
        );
        assert.match(elements.sessionError.textContent, /Invalid session port/);
    }
});

test("session URLs retain the page's host, including IPv6", () => {
    const elements = render("?streamlit_port=18501", "http://[::1]:18080");
    assert.equal(elements.chat.src, "http://[::1]:18501/");
});
