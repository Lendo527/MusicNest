"""R6-A11: 前端 ESM 拆分护栏（MN 桥接完整性 / 视图注册表 / 模块语法）

拆分口径：app/static/js/app.js 从单文件拆成 core/ + views/ 的原生 ESM 模块，
index.html 的内联事件继续只认 window.MN。这里用静态检查固定三件事：
1. index.html 与各模块里出现的每个 MN.xxx 都能在 bridge.js 找到定义；
2. 视图注册表的 id 与 page-<id> section、侧边栏 data-page 一一对应；
3. 每个模块都能按 ESM 解析（node），且入口不再回涨成单文件。
"""

import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "app" / "static" / "js"
HTML = ROOT / "app" / "templates" / "index.html"
BRIDGE = JS_DIR / "bridge.js"


def _bridge_keys():
    src = BRIDGE.read_text(encoding="utf-8")
    obj = re.search(r"const MN = \{(.*?)\n\};", src, re.S)
    assert obj, "bridge.js 里找不到 const MN = {...} 桥接对象"
    keys = set(re.findall(r"^\s{4}([A-Za-z_$][\w$]*),", obj.group(1), re.M))
    keys |= set(re.findall(r"^MN\.([A-Za-z_$][\w$]*) =", src, re.M))
    return keys


def _module_files():
    return sorted(p for p in JS_DIR.rglob("*.js"))


def test_mn_bridge_covers_all_references():
    """index.html 内联事件 + 模块内模板字符串里的 MN.xxx 必须全部有定义"""
    html_refs = set(re.findall(r"MN\.([A-Za-z_$][\w$]*)", HTML.read_text(encoding="utf-8")))
    js_refs = set()
    for path in _module_files():
        if path.name == "bridge.js":
            continue
        js_refs |= set(re.findall(r"MN\.([A-Za-z_$][\w$]*)", path.read_text(encoding="utf-8")))
    keys = _bridge_keys()
    missing = sorted((html_refs | js_refs) - keys)
    assert not missing, f"bridge.js 缺少这些 MN 桥接定义: {missing}"
    assert len(keys) >= 150, f"MN 桥接疑似被裁剪，仅剩 {len(keys)} 个键"
    # 桥接必须挂到 window（内联事件在全局作用域求值）
    assert "window.MN = MN;" in BRIDGE.read_text(encoding="utf-8")


def test_view_registry_matches_html():
    """注册表 id 必须与 page-<id> section、侧边栏 data-page 完全一致"""
    html = HTML.read_text(encoding="utf-8")
    src = (JS_DIR / "views" / "index.js").read_text(encoding="utf-8")
    ids = set(re.findall(r"id: '([^']+)'", src))
    sections = set(re.findall(r'<section class="page-section[^"]*" id="page-([^"]+)"', html))
    navs = set(re.findall(r'data-page="([^"]+)"', html))
    assert ids, "views/index.js 没有注册任何视图"
    assert ids == sections, f"注册表与 section 不一致: 缺 {sorted(sections - ids)} 多 {sorted(ids - sections)}"
    assert ids == navs, f"注册表与侧边栏不一致: 缺 {sorted(navs - ids)} 多 {sorted(ids - navs)}"


def test_entry_is_thin_module_loader():
    """app.js 只做模块装配 + init，不再回涨成单文件"""
    entry = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert len(entry.splitlines()) <= 120, "app.js 又变成大文件了，新增页面请放 views/"
    assert "import './bridge.js';" in entry
    assert "import './views/index.js';" in entry
    assert "initNavigation();" in entry and "init();" in entry
    html = HTML.read_text(encoding="utf-8")
    scripts = re.findall(r'<script[^>]*src="([^"]+)"', html)
    assert scripts == ["/static/vendor/bootstrap.bundle.min.js", "/static/js/app.js"]
    assert '<script type="module" src="/static/js/app.js"></script>' in html
    for mod in ("core/api.js", "core/ui.js", "core/views.js", "views/index.js", "views/nav.js"):
        assert (JS_DIR / mod).is_file(), f"缺少拆分模块 {mod}"


def test_module_imports_resolve_and_no_commonjs():
    """import 相对路径必须存在；模块里不允许混入 CommonJS"""
    problems = []
    for path in _module_files():
        src = path.read_text(encoding="utf-8")
        for target in re.findall(r"from '(\.{1,2}/[^']+)'", src):
            if not (path.parent / target).resolve().is_file():
                problems.append(f"{path.relative_to(ROOT)} -> {target}")
        if re.search(r"\brequire\s*\(|\bmodule\.exports\b", src):
            problems.append(f"{path.relative_to(ROOT)} 含 CommonJS 写法")
    assert not problems, f"模块导入/格式问题: {problems}"


def test_all_modules_parse_as_esm():
    """无构建链兜底：node 按 ESM 解析每个模块（CI 与本机同口径）"""
    node = shutil.which("node")
    assert node, "缺少 node，无法执行 ESM 语法检查（CI 环境必须安装 Node）"
    failed = []
    for path in _module_files():
        r = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=path.read_text(encoding="utf-8"),
            text=True,
            capture_output=True,
        )
        if r.returncode != 0:
            failed.append(f"{path.relative_to(ROOT)}: {r.stderr.strip()[:300]}")
    assert not failed, "ESM 语法检查失败:\n" + "\n".join(failed)
