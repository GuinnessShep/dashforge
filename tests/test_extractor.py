from dashforge.extractor import extract_from_patch, extract_from_text

# Built at runtime so GitHub push protection does not classify test fixtures
# as real leaked secrets.
KEY = "sk-" + "a1b2c3d4e5f60718293a4b5c6d7e8f90"
DS_KEY = "sk-" + "0f1e2d3c4b5a69788776655443322110"
PATCH_KEY = "sk-" + "b1c2d3e4f5a6978877665544332211ff"
PLAN_KEY = "sk-sp-" + "Abc123def456ghi789jkl012mno345"


def test_standard_key():
    text = f"DASHSCOPE_API_KEY={KEY}\n"
    keys = extract_from_text(text, ".env")
    assert [k.key for k in keys] == [KEY]
    assert keys[0].kind == "standard"
    assert keys[0].confidence > 0.6


def test_placeholder_rejected():
    text = 'DASHSCOPE_API_KEY="sk-your-dashscope-api-key-here"\nDASHSCOPE_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\n'
    assert extract_from_text(text) == []


def test_deepseek_not_dashscope():
    text = f"DEEPSEEK_API_KEY={DS_KEY}\n"
    assert extract_from_text(text, ".env") == []


def test_generic_key_in_dashscope_file():
    text = (
        "DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1\n"
        f"OPENAI_API_KEY={KEY}\n"
    )
    keys = extract_from_text(text, ".env")
    assert len(keys) == 1


def test_plan_key():
    text = f"export DASHSCOPE_API_KEY={PLAN_KEY}\n"
    keys = extract_from_text(text, ".env")
    assert len(keys) == 1
    assert keys[0].kind == "plan"


def test_masked_rejected():
    text = "DASHSCOPE_API_KEY=sk-********************************\n"
    assert extract_from_text(text) == []


def test_patch_only_added_lines():
    patch = (
        "--- a/.env\n"
        "+++ b/.env\n"
        f"-DASHSCOPE_API_KEY={KEY}\n"
        f"+DASHSCOPE_API_KEY={PATCH_KEY}\n"
    )
    keys = extract_from_patch(patch)
    assert [k.key for k in keys] == [PATCH_KEY]


def test_openrouter_not_dashscope():
    or_key = "sk-or-v1-" + "0123456789abcdef0123456789abcdef"
    text = f"DASHSCOPE_API_KEY={KEY}\nOPENROUTER_API_KEY={or_key}\n"
    keys = extract_from_text(text)
    assert len(keys) == 1
    assert keys[0].key.startswith("sk-a1b2")
