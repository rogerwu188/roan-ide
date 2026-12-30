"""Deterministic payload rules shared by task and dedicated cleanup. No file contents here."""
import re

PACKAGES = frozenset("""
    .zip .7z .rar .tar .tgz .tbz .tbz2 .txz .gz .xz .lz .lz4 .zst .bz2 .br .jar .war .aar
    .whl .deb .rpm .dmg .pkg .msi .exe .apk .aab .ipa .appimage .iso .img .msix .vsix .crx .bundle .asar .tarball .sha256 .sha512
""".split())
MEDIA = frozenset("""
    .mp4 .mov .webm .avi .mkv .m4v .mpg .mpeg .mxf .wmv .flv .m2ts .wav .mp3 .aac .aiff .m4a .flac
    .ogg .opus .wma .mid .midi .srt .vtt .png .gif .jpg .jpeg .webp .svg .bmp .tif .tiff .heic .avif
    .exr .dpx .ico .psd .ai .indd .blend .glb .gltf .fbx .stl .usdz .dwg .dxf
""".split())
DOCUMENTS = frozenset("""
    .pdf .txt .md .rst .doc .docx .rtf .odt .pages .ppt .pptx .odp .keynote .epub .xls .xlsx .xlsm
    .numbers .ods .ipynb .diff .patch .tex
""".split())
DATA = frozenset("""
    .csv .tsv .json .jsonl .ndjson .geojson .xml .parquet .arrow .feather .avro .orc .npy .npz
    .dta .sas7bdat .sav .hdf5 .h5 .rds .mat .dat .bin .sql .dump .bak .pt .pth .onnx .gguf .ggml
    .safetensors .ckpt .pkl .pickle .joblib .tflite .keras .pb .model .weights .mlmodel .tfrecord
""".split())
DATABASE = re.compile(r"\.(?:sqlite[23]?|db3?|duckdb|mdb|accdb|dbf)(?:-wal|-shm|-journal|\.wal)?$", re.I)
RELEASE = frozenset({".box-release", "release", "releases", "deliverables", "exports", "交付", "发布包"})
DATA_DIRS = {"data", "datasets", "dataset", "models", "database", "databases", "business_data",
             "business-data", "formal_data", "formal-data", "正式数据", "业务数据"}
REBUILDABLE = frozenset("""
    .ar-render node_modules .venv venv .virtualenv .tox .nox __pycache__ .pytest_cache .mypy_cache .ruff_cache
    .cache cache caches .parcel-cache .gradle .turbo .next .nuxt coverage .coverage deps dependencies
    bower_components site-packages dist-packages packages-cache .npm .pnpm-store .yarn .uv-cache
    log logs .logs tmp temp .tmp frames render_frames render-frames frame_sequence intermediate intermediates
    scratch proxies .ar-meta .ar-session-slim 临时文件 缓存 中间文件 渲染帧 中间帧
""".split())
TEMP = re.compile(r"(?:\.log(?:\.\d+)?(?:\.gz)?|\.(?:tmp|temp|part|partial|crdownload|pyc|pyo|o|obj\.tmp|"
                  r"class|tsbuildinfo|swp|swo|gcda|gcno)|~)$", re.I)
FRAME = re.compile(r"^(?:frame[._-]?|渲染帧|中间帧)\d+$", re.I)
# Text-only Git rescue can keep the stylesheet but cannot carry its binary fonts.
FONTS = frozenset({".woff", ".woff2", ".ttf", ".otf", ".ttc", ".eot"})
SUFFIXES = PACKAGES | MEDIA | DOCUMENTS | DATA | FONTS


def process(rel):
    parents = {p.casefold() for p in rel.parent.parts}
    if parents & REBUILDABLE or TEMP.search(rel.name) or rel.name in (".DS_Store", "pyvenv.cfg"):
        return True
    if (rel.name.lower() == "worker-configuration.d.ts"
            or "generated" in parents and rel.name.lower().endswith((".js", ".ts", ".js.map"))):
        return True
    if (rel.suffix.casefold() in MEDIA and FRAME.match(rel.stem)
            and not parents & (RELEASE | DATA_DIRS | {"fixtures", "__fixtures__"})):
        return True
    return (rel.stem.casefold() in ("tmp", "temp", "scratch", "cache")
            and rel.suffix.casefold() in DATA and not parents & RELEASE)


def payload(rel):
    """A build directory can contain both intermediate objects and a finished installer."""
    parents = {p.casefold() for p in rel.parent.parts}
    return bool(parents & (RELEASE | DATA_DIRS) or rel.suffix.casefold() in SUFFIXES or DATABASE.search(rel.name))
