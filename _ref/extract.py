import re, html, io, sys
p = r"_ref\article.html"
s = io.open(p, encoding="utf-8", errors="ignore").read()

def meta(name):
    m = re.search(r'<meta\s+property="%s"\s+content="([^"]*)"' % re.escape(name), s)
    return html.unescape(m.group(1)) if m else None
print("TITLE:", meta("og:title"))
print("DESC:", meta("og:description"))
print("AUTHOR:", meta("og:article:author"))
print("=" * 60)

m = re.search(r'<div class="rich_media_content[^"]*"[^>]*id="js_content"[^>]*>(.*?)</div>\s*<script', s, re.S)
if not m:
    m = re.search(r'id="js_content"[^>]*>(.*?)</div>', s, re.S)
body = m.group(1) if m else ""
print("BODY LEN:", len(body))
# replace block tags with newlines
body = re.sub(r'<(br|/p|/section|/div|/li|/h\d|/tr)[^>]*>', "\n", body)
body = re.sub(r'<img[^>]*data-src="([^"]*)"[^>]*>', r'[IMG:\1]\n', body)
body = re.sub(r'<[^>]+>', '', body)
body = html.unescape(body)
lines = [l.strip() for l in body.split("\n")]
out = []
for l in lines:
    if l:
        out.append(l)
txt = "\n".join(out)
io.open(r"_ref\article.txt", "w", encoding="utf-8").write(txt)
print("TXT LEN:", len(txt))
print(txt[:6000])
