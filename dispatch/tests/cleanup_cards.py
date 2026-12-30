"""Render the same cleanup receipt in the short view and expanded terminal card."""
import json
import subprocess

from page_source import page


def cards(reports, details=True):
    html = page()
    js = html[html.index("const pad = (n) =>"):html.index("// Chinese keeps the short forms")]
    js += html[html.index("const diskClass ="):html.index("const fmtAgo =")]
    js += html[html.index("function cleanupReport("):html.index("// 订阅「订阅 剩")]
    js += """
const statusKey = r => r?.status_i18n?.key || r?.status;
function el(tag, props, ...kids) {
  return {tag, props, kids: kids.flat().filter(k => k != null && k !== false)};
}
const text = n => n?.kids ? n.kids.map(text).join(" ") : String(n);
const titles = n => n?.kids ? [n.props.title, ...n.kids.flatMap(titles)].filter(Boolean) : [];
const reports = %s;
console.log(JSON.stringify(reports.map(r => {
  const [summary, detail] = cleanupReport(r, %s);
  return {summary: text(summary), tone: summary.kids[0].props.class || "", details: detail ? text(detail) : "",
          tips: [...titles(summary), ...titles(detail)]};
})));
""" % (json.dumps(reports), "{opened: new Set()}" if details else "{}")
    return json.loads(subprocess.check_output(["node", "-"], input=js, text=True))
