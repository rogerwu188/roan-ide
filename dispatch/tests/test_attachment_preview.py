"""Task detail previews and downloads with local responses for both kinds of attachment."""
import shutil
import subprocess

import pytest

from page_source import page


def test_attachment_previews():
    if not shutil.which("node") or subprocess.run(
        ["node", "-e", "require.resolve('jsdom')"], capture_output=True, timeout=10
    ).returncode:
        pytest.skip("requires Node and jsdom")
    node = ["node"]
    if subprocess.check_output(["node", "--version"], text=True, timeout=10).startswith("v12."):
        node += ["--harmony-optional-chaining", "--harmony-nullish"]
    html = page()
    js = html[html.index("function el(tag,"):html.index("// For append / replaceChildren")]
    js += html[html.index("const fmtSize ="):html.index("let attachCfg")]
    js += html[html.index("function verificationText("):html.index("function renderAttachments(")]
    subprocess.run([*node, "-"], input=js + r"""
const assert = require("assert").strict;
const {document, Node} = new (require("jsdom").JSDOM)().window;
const TERMINAL = new Set(), finishingBar = () => null, fmtShort = () => "", accountEpoch = 1, apiKey = "";
const office = "application/vnd.openxmlformats-officedocument.";
// A missing payload means the file must never be fetched for preview.
const cases = [
  ["docx", office + "wordprocessingml.document"],
  ["xlsx", office + "spreadsheetml.sheet"],
  ["pptx", office + "presentationml.presentation"],
  ["zip", "application/zip"],
  ["gz", "application/gzip; name=report.xml"],
  ["jsonseq", "application/json-seq"],
  ["bin", "text/plain", Uint8Array.of(97, 255, 98)],
  ["nul", "application/json", Uint8Array.of(97, 0, 98)],
  ["json", " Application/JSON ; charset=utf-8", '{"a":1}'],
  ["xml", "application/xml", "<a>文</a>"],
  ["md", "text/markdown", "# 标题"],
  ["txt", "text/plain", "hello"],
  ["csv", "text/csv; charset=UTF-8", "a,b"],
  ["yaml", "application/yaml", "a: b"],
  ["yml", "application/x-yaml", "a: b"],
  ["markdown", "application/markdown", "**bold**"],
  ["jsonld", "application/ld+json; charset=utf-8", "{}"],
  ["atom", "application/atom+xml", "<feed/>"]
];
let bytes, saved;
const requests = [];
async function fetch(url) {
  requests.push(url);
  return {status:200, arrayBuffer:async () => bytes.buffer, body:bytes,
    headers:{get:key => key === "Content-Disposition" ? "attachment" : null}};
}
saveOutput = async (response, file) => { saved = [file.name, response.body]; };
(async () => {
  for (const [id, mime, data] of cases) {
    const text = typeof data === "string", name = "sample." + id;
    bytes = text ? new TextEncoder().encode(data) : data || Uint8Array.of(80, 75, 3, 4, 0, 255);
    const file = {id, name, mime, size:bytes.length, status:"ready", url:"/preview", download_url:"/download"};
    const task = {id:"task", outputs:[file]};
    const input = attItem(file), output = el("div");
    document.body.replaceChildren(input, output);
    renderOutputs(output, task);
    await new Promise(setImmediate);
    renderOutputs(output, task);
    for (const box of [input, output]) {
      assert(box.textContent.includes(name) && box.textContent.includes(fmtSize(bytes.length)), name);
      assert.deepEqual([...box.querySelectorAll("pre")].map(p => p.textContent), text ? [data] : [], name);
    }
    assert.equal(input.querySelector("a.dl").getAttribute("href"), "/download");
    assert.equal(output.querySelectorAll(".att:not(:empty)").length, text ? 1 : 0, name);
    assert.deepEqual(requests, data === undefined ? [] : ["/preview", "/preview"], name);
    const button = output.querySelector(".outputFile button");
    assert.equal(button.textContent, "下载");
    button.click();
    await new Promise(setImmediate);
    assert.equal(requests.pop(), "/v1/tasks/task/outputs/" + id + "/download");
    assert.deepEqual(saved, [name, bytes]);
    requests.length = 0;
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
""", text=True, check=True, timeout=30)
