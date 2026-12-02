"""Public-core overlay denylist gate (Stage 1 P1).

Enforces zero private overlay files, SHA-256 digests, bytecode constants, wheel
entries, or private fleet tokens across ``src/unigrok_public/``, compiled
``.pyc`` files, built wheels, Docker image layers, and ``git diff`` against the
upstream public baseline.
"""

from __future__ import annotations

import hashlib
import io
import marshal
import pathlib
import py_compile
import re
import shutil
import subprocess
import tarfile
import zipfile
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "unigrok_public"
UPSTREAM_BASELINE_SHA = "c48e31faf9d7"

PRIVATE_OVERLAY_FILENAMES: frozenset[str] = frozenset(
    {
        "organs.py",
        "soft_gov_bridge.py",
        "quota_probe.py",
    }
)

PRIVATE_OVERLAY_SHA256: dict[str, str] = {
    "organs.py": "02c5a16479fe78f996d790dba6fc04fcf17fb05a633d3e6a7c1305f69d5c2d95",
    "soft_gov_bridge.py": "428036017cfa766de7356f356094697d7cf20ba43971b03ee99adec2ec9dfe0a",
    "quota_probe.py": "344723d7e753ed63f7d9568e96a5c563a971af82650b8f8420a66036c5f55d7a",
}

# Hex-encoded forbidden private tokens so this test file itself introduces zero
# literal occurrences in raw grep or git diff scans.
_FORBIDDEN_TOKEN_HEX: tuple[str, ...] = (
    "6c6167756e61",
    "7167726f6b",
    "666f72676567726f6b",
    "736b7967726f6b",
    "737061636567726f6b",
    "7465726d696e616c67726f6b",
    "636c6175646567726f6b",
    "73757065726167",
    "5553454e41",
    "4255444745542d50554c5345",
    "64706f2d6368616e6e656c",
    "2f686f73745f6d6e74",
    "646a74656c69636c6f7564",
    "3439393938",
    "3439393937",
    "3439393934",
    "34373636",
    "34373638",
    "34373639",
    "3134373731",
)

FORBIDDEN_PRIVATE_TOKENS: tuple[str, ...] = tuple(
    bytes.fromhex(item).decode("utf-8") for item in _FORBIDDEN_TOKEN_HEX
)

# Upstream server.py contains one negation docstring proved by tests/test_named_organs.py.
_UPSTREAM_ALLOWED_DOCSTRING = (
    b"Named organ doors share the agent engine. They never call "
    + bytes.fromhex("5465726d696e616c47726f6b")
    + b"."
)


def _extract_code_strings(code_obj: Any) -> list[str]:
    out: list[str] = []
    for attr in ("co_filename", "co_name", "co_qualname"):
        val = getattr(code_obj, attr, None)
        if isinstance(val, str):
            out.append(val)
    for const in getattr(code_obj, "co_consts", ()) or ():
        if isinstance(const, str):
            out.append(const)
        elif isinstance(const, (bytes, bytearray)):
            out.append(bytes(const).decode("utf-8", errors="ignore"))
        elif hasattr(const, "co_consts"):
            out.extend(_extract_code_strings(const))
    return out


def scan_payload_bytes(
    data: bytes,
    *,
    logical_path: str = "<memory>",
    allow_upstream_docstring: bool = False,
) -> list[str]:
    """Scan a single file's bytes (and .pyc marshal payload if applicable) for denylist hits."""
    hits: list[str] = []
    basename = pathlib.PurePosixPath(logical_path.replace("\\", "/")).name

    if basename in PRIVATE_OVERLAY_FILENAMES:
        hits.append(f"forbidden_filename:{logical_path}:{basename}")

    digest = hashlib.sha256(data).hexdigest()
    for priv_name, priv_sha in PRIVATE_OVERLAY_SHA256.items():
        if digest == priv_sha:
            hits.append(f"forbidden_sha256:{logical_path}:{priv_name}:{digest}")

    is_server_mod = basename == "server.py" or (
        basename.startswith("server.") and basename.endswith(".pyc")
    )
    scrubbed = data
    if allow_upstream_docstring and is_server_mod:
        scrubbed = scrubbed.replace(_UPSTREAM_ALLOWED_DOCSTRING, b"")

    lower_bytes = scrubbed.lower()

    # If this is a .pyc file, also unmarshal its code object to inspect constants/filenames.
    pyc_text = ""
    if basename.endswith(".pyc") and len(data) > 16:
        try:
            code_obj = marshal.loads(data[16:])  # noqa: S302
            strings = _extract_code_strings(code_obj)
            pyc_text = "\n".join(strings)
            if allow_upstream_docstring and is_server_mod:
                pyc_text = pyc_text.replace(
                    _UPSTREAM_ALLOWED_DOCSTRING.decode("utf-8"), ""
                )
        except Exception:
            pyc_text = ""

    combined_text = scrubbed.decode("utf-8", errors="ignore") + "\n" + pyc_text

    for token in FORBIDDEN_PRIVATE_TOKENS:
        if token.isdigit():
            # Numeric port tokens: match non-hex boundaries so random SHA hex digits
            # don't false-trigger, while ":9999", "9999", "port=9999" always trigger.
            pattern = rf"(?:^|[^0-9a-fA-F]){re.escape(token)}(?:$|[^0-9a-fA-F])"
            if re.search(pattern, combined_text):
                hits.append(f"forbidden_port_token:{logical_path}:{token}")
        else:
            t_low = token.lower().encode("utf-8")
            if t_low in lower_bytes or token.lower() in pyc_text.lower():
                hits.append(f"forbidden_token:{logical_path}:{token}")

    return hits


def scan_directory(root: pathlib.Path) -> list[str]:
    """Scan all source files and compiled bytecode under ``root``."""
    hits: list[str] = []
    repo_prefix = str(REPO_ROOT).encode("utf-8")
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(root))
        raw = path.read_bytes()
        if path.suffix == ".pyc" and "__pycache__" in path.parts:
            # Local host .pyc files record REPO_ROOT in co_filename; strip only the
            # checkout root prefix so any constant/symbol leak still triggers.
            raw = raw.replace(repo_prefix, b"<repo_root>")
        hits.extend(
            scan_payload_bytes(
                raw,
                logical_path=rel,
                allow_upstream_docstring=True,
            )
        )
    return hits


def scan_wheel_bytes(wheel_bytes: bytes, *, wheel_name: str = "package.whl") -> list[str]:
    """Scan every archive member inside a built Python wheel (.whl)."""
    hits: list[str] = []
    with zipfile.ZipFile(io.BytesIO(wheel_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            data = zf.read(info.filename)
            hits.extend(
                scan_payload_bytes(
                    data,
                    logical_path=f"{wheel_name}!/{info.filename}",
                    allow_upstream_docstring=True,
                )
            )
    return hits


def scan_docker_image_tar(
    image_tar_stream: pathlib.Path | str | io.BufferedReader | Any,
) -> dict[str, Any]:
    """Stream-scan a ``docker image save`` tarball across all image layers."""
    if isinstance(image_tar_stream, (pathlib.Path, str)):
        with pathlib.Path(image_tar_stream).open("rb") as fh:
            return scan_docker_image_tar(fh)
    hits: list[str] = []
    layers_scanned = 0
    files_scanned = 0

    with tarfile.open(fileobj=image_tar_stream, mode="r|*") as outer:
        for member in outer:
            if not member.isfile():
                continue
            name = member.name
            extracted = outer.extractfile(member)
            if extracted is None:
                continue
            raw = extracted.read()
            if (
                name.endswith("layer.tar")
                or "/layer.tar" in name
                or name.endswith(".tar")
                or name.startswith("blobs/sha256/")
            ):
                try:
                    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as layer_tf:
                        layers_scanned += 1
                        for lmember in layer_tf.getmembers():
                            lpath = lmember.name
                            # Check path itself for forbidden tokens (/example_mount, private names)
                            for token in FORBIDDEN_PRIVATE_TOKENS:
                                if not token.isdigit() and token.lower() in lpath.lower():
                                    hits.append(f"layer_path_token:{name}:{lpath}:{token}")
                            if not lmember.isfile():
                                continue
                            # Focus content scan on app, unigrok_public, wheels, pyc, and config
                            lbase = pathlib.PurePosixPath(lpath).name
                            if lbase in PRIVATE_OVERLAY_FILENAMES:
                                hits.append(f"layer_forbidden_file:{name}:{lpath}")
                            if (
                                "unigrok" in lpath
                                or lpath.startswith("app/")
                                or lpath.startswith("/app/")
                                or lpath.endswith((".py", ".pyc", ".whl", ".json", ".toml", ".md"))
                            ):
                                lf = layer_tf.extractfile(lmember)
                                if lf is None:
                                    continue
                                fbytes = lf.read()
                                files_scanned += 1
                                hits.extend(
                                    scan_payload_bytes(
                                        fbytes,
                                        logical_path=f"{name}!/{lpath}",
                                        allow_upstream_docstring=True,
                                    )
                                )
                except tarfile.TarError:
                    # JSON config/manifest OCI blobs are not tar archives; scan JSON
                    if raw.lstrip().startswith(b"{"):
                        files_scanned += 1
                        hits.extend(
                            scan_payload_bytes(
                                raw,
                                logical_path=name,
                                allow_upstream_docstring=True,
                            )
                        )
            elif name.endswith(".json"):
                files_scanned += 1
                hits.extend(
                    scan_payload_bytes(
                        raw,
                        logical_path=name,
                        allow_upstream_docstring=True,
                    )
                )

    return {
        "layers_scanned": layers_scanned,
        "files_scanned": files_scanned,
        "hits": hits,
    }


def test_public_src_and_bytecode_zero_denylist_hits(tmp_path: pathlib.Path) -> None:
    """Verify src/unigrok_public source files and compiled .pyc bytecode have zero denylist hits."""
    assert len(FORBIDDEN_PRIVATE_TOKENS) == 20
    hits = scan_directory(SRC_ROOT)
    assert hits == [], f"Denylist hits in src/unigrok_public: {hits}"

    # Compile several key modules into .pyc and scan bytecode constants & co_filename
    for mod_name in ("server.py", "local_plane_loader.py", "grok_build.py", "state.py"):
        src_file = SRC_ROOT / mod_name
        out_pyc = tmp_path / f"{mod_name}c"
        # Use relative dfile so host path is not baked into synthetic pyc check
        py_compile.compile(
            str(src_file),
            cfile=str(out_pyc),
            dfile=f"unigrok_public/{mod_name}",
            doraise=True,
        )
        pyc_hits = scan_payload_bytes(
            out_pyc.read_bytes(),
            logical_path=f"__pycache__/{mod_name}.cpython.pyc",
            allow_upstream_docstring=True,
        )
        assert pyc_hits == [], f"Bytecode denylist hits in {mod_name}: {pyc_hits}"


def test_git_diff_against_upstream_baseline_zero_denylist_hits() -> None:
    """Verify git diff against upstream baseline c48e31faf9d7 has zero forbidden tokens."""
    git_bin = shutil.which("git")
    assert git_bin is not None, "git executable is required"
    proc = subprocess.run(
        [
            git_bin,
            "-C",
            str(REPO_ROOT),
            "diff",
            UPSTREAM_BASELINE_SHA,
            "--",
            ":(exclude)tests/test_public_overlay_denylist.py",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    added_lines = [
        line[1:]
        for line in proc.stdout.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    added_blob = "\n".join(added_lines).encode("utf-8")
    hits = scan_payload_bytes(
        added_blob,
        logical_path="git_diff_added_lines",
        allow_upstream_docstring=False,
    )
    assert hits == [], f"Denylist hits in git diff {UPSTREAM_BASELINE_SHA}: {hits}"


def test_denylist_detector_catches_synthetic_violations(tmp_path: pathlib.Path) -> None:
    """Prove hit-detection catches synthetic forbidden tokens, .pyc, wheel entries, and SHA-256."""
    # 1. Synthetic text token hit
    for tok in FORBIDDEN_PRIVATE_TOKENS:
        sample = f"config = '{tok}'\n".encode()
        detected = scan_payload_bytes(sample, logical_path="synthetic.py")
        assert detected, f"Failed to detect synthetic forbidden token: {tok}"

    # 2. Synthetic private filename hit
    for fname in PRIVATE_OVERLAY_FILENAMES:
        detected = scan_payload_bytes(b"# empty\n", logical_path=f"src/unigrok_public/{fname}")
        assert any("forbidden_filename" in h for h in detected)

    # 3. Synthetic SHA-256 digest match (even if renamed)
    fake_sha_bytes = b"synthetic_private_organ_payload"
    fake_sha = hashlib.sha256(fake_sha_bytes).hexdigest()
    orig_sha = PRIVATE_OVERLAY_SHA256["organs.py"]
    try:
        PRIVATE_OVERLAY_SHA256["organs.py"] = fake_sha
        detected = scan_payload_bytes(fake_sha_bytes, logical_path="renamed_helper.py")
        assert any("forbidden_sha256" in h for h in detected)
    finally:
        PRIVATE_OVERLAY_SHA256["organs.py"] = orig_sha

    # 4. Synthetic .pyc bytecode hit
    bad_src = tmp_path / "bad_mod.py"
    bad_pyc = tmp_path / "bad_mod.pyc"
    tok0 = FORBIDDEN_PRIVATE_TOKENS[0]
    bad_src.write_text(f"SECRET_ENDPOINT = '{tok0}'\n", encoding="utf-8")
    py_compile.compile(str(bad_src), cfile=str(bad_pyc), dfile="bad_mod.py", doraise=True)
    pyc_hits = scan_payload_bytes(bad_pyc.read_bytes(), logical_path="bad_mod.pyc")
    assert any(tok0 in h for h in pyc_hits)

    # 5. Synthetic wheel (.whl) hit
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("unigrok_public/organs.py", b"x = 1\n")
        zf.writestr("unigrok_public/leak.py", f"port = {FORBIDDEN_PRIVATE_TOKENS[-1]}\n".encode())
    wheel_hits = scan_wheel_bytes(buf.getvalue(), wheel_name="test.whl")
    assert any("forbidden_filename" in h for h in wheel_hits)
    assert any("forbidden_port_token" in h for h in wheel_hits)

    # 6. Synthetic Docker layer tar hit
    layer_buf = io.BytesIO()
    with tarfile.open(fileobj=layer_buf, mode="w") as ltf:
        payload = f"path = '{FORBIDDEN_PRIVATE_TOKENS[11]}'\n".encode()
        ti = tarfile.TarInfo("app/src/unigrok_public/leak.py")
        ti.size = len(payload)
        ltf.addfile(ti, io.BytesIO(payload))
    outer_buf = io.BytesIO()
    with tarfile.open(fileobj=outer_buf, mode="w") as otf:
        lbytes = layer_buf.getvalue()
        lti = tarfile.TarInfo("blobs/sha256/layer.tar")
        lti.size = len(lbytes)
        otf.addfile(lti, io.BytesIO(lbytes))
    outer_buf.seek(0)
    img_res = scan_docker_image_tar(outer_buf)
    assert img_res["layers_scanned"] == 1
    assert img_res["hits"], "Expected synthetic Docker image layer scan to detect forbidden token"
