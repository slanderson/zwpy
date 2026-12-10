"""Offline tests for Stage B curation targets, prompt schema, quota ledger, and validator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zwpy.etl.curate_senses import (
    BatchContentError,
    BatchCurationResponse,
    CuratedSense,
    HeadwordCuration,
    QuotaExhaustedError,
    QuotaLedger,
    ReadingCuration,
    TransientServiceError,
    _is_daily_quota_error,
    append_curated_records,
    build_batch_user_prompt,
    build_dereferenced_json_schema,
    canonicalize_jsonl,
    validate_batch_response,
)
from zwpy.etl.curation_targets import (
    BENCHMARK_HEADWORDS,
    load_target_headwords,
    partition_into_batches,
)
from zwpy.etl.curate_examples import (
    BatchExampleResponse,
    GeneratedExample,
    append_example_records,
    build_example_batches,
    build_example_prompt,
    canonicalize_examples_jsonl,
    filter_pending_bundles,
    load_example_targets,
    load_existing_examples,
    validate_example_batch,
)
from zwpy.etl.validate_curated import (
    check_example_sentence,
    check_pinyin_alignment,
    validate_curated_examples,
    validate_curated_senses,
)

REF_DB = Path(__file__).resolve().parent.parent / "data" / "ref.db"


def test_dereferenced_json_schema_has_no_refs():
    schema = build_dereferenced_json_schema(BatchCurationResponse)
    dumped = json.dumps(schema)
    assert '"$ref"' not in dumped
    assert '"$defs"' not in dumped
    assert schema["type"] == "object"
    assert "headwords" in schema["properties"]


def test_target_selection_and_batch_partitioning():
    assert REF_DB.exists(), "Run build_ref before running curation tests"
    bench = load_target_headwords(REF_DB, scope="benchmark")
    assert len(bench) == len(BENCHMARK_HEADWORDS)

    # 花 should include only the real huā reading (excluding #surname, 芲, 蘤)
    hua = next(b for b in bench if b.simplified == "花")
    assert [r.concept_key for r in hua.readings] == ["lex:花|花|hua1"]
    assert hua.is_complex is True

    # 还 should include hái and huán together (excluding #surname)
    huan = next(b for b in bench if b.simplified == "还")
    assert {r.concept_key for r in huan.readings} == {"lex:还|還|hai2", "lex:还|還|huan2"}

    # 发 should include 發 (fā) and 髮 (fà) together
    fa = next(b for b in bench if b.simplified == "发")
    assert {(r.pinyin_num, r.traditional) for r in fa.readings} == {("fa1", "發"), ("fa4", "髮")}

    # Orthographic doublets (哪里 哪裏/哪裡, 恶心 惡心/噁心, 鲜 鮮/鱻) must be deduplicated cleanly
    doublets = load_target_headwords(REF_DB, only_headwords=["哪里", "恶心", "鲜", "台"])
    by_s = {b.simplified: b for b in doublets}
    assert len(by_s["哪里"].readings) == 1
    assert len(by_s["恶心"].readings) == 2
    assert len(by_s["鲜"].readings) == 2
    # Genuine Traditional splits on 台 (臺/檯/颱) must be preserved
    assert len(by_s["台"].readings) >= 3

    # Prompt contains exact concept_keys
    prompt = build_batch_user_prompt([hua, huan])
    assert "lex:花|花|hua1" in prompt
    assert "lex:还|還|hai2" in prompt
    assert "lex:还|還|huan2" in prompt

    batches = partition_into_batches(bench, complex_batch_size=4, simple_batch_size=12)
    assert sum(len(b) for b in batches) == len(bench)
    assert all(len(b) <= 12 for b in batches)


def test_validate_batch_response_accepts_clean_and_rejects_hallucinations(tmp_path: Path):
    bundles = load_target_headwords(REF_DB, only_headwords=["花", "还"])
    good_resp = BatchCurationResponse(
        headwords=[
            HeadwordCuration(
                simplified="花",
                readings=[
                    ReadingCuration(
                        concept_key="lex:花|花|hua1",
                        reading_rank=1,
                        reading_tier="core",
                        classifiers=["朵", "支"],
                        senses=[
                            CuratedSense(id="1", pos="n", gloss="flower; blossom", tier="core"),
                            CuratedSense(id="2", pos="v", gloss="to spend (time, money)", tier="core"),
                            CuratedSense(id="3", pos="adj", gloss="patterned; blurred", tier="secondary"),
                        ],
                    )
                ],
            ),
            HeadwordCuration(
                simplified="还",
                readings=[
                    ReadingCuration(
                        concept_key="lex:还|還|hai2",
                        reading_rank=1,
                        reading_tier="core",
                        senses=[
                            CuratedSense(id="1", pos="adv", gloss="still; yet; also", tier="core"),
                        ],
                    ),
                    ReadingCuration(
                        concept_key="lex:还|還|huan2",
                        reading_rank=2,
                        reading_tier="core",
                        senses=[
                            CuratedSense(id="1", pos="v", gloss="to return; to give back; to repay", tier="core"),
                        ],
                    ),
                ],
            ),
        ]
    )

    records, warnings = validate_batch_response(bundles, good_resp, model="gemini-2.5-flash")
    assert warnings == []
    assert len(records) == 3

    # Write to JSONL, canonicalize, and run full validator against ref.db
    out = tmp_path / "curated_senses.jsonl"
    append_curated_records(out, records)
    append_curated_records(out, records[:1])  # intentional duplicate
    assert canonicalize_jsonl(out) == 3

    report = validate_curated_senses(out, REF_DB)
    assert report.total_records == 3
    assert report.errors == []

    # Hallucinated concept_key must be rejected cleanly
    bad_resp = BatchCurationResponse(
        headwords=[
            HeadwordCuration(
                simplified="花",
                readings=[
                    ReadingCuration(
                        concept_key="lex:花|花|hua99",
                        reading_rank=1,
                        reading_tier="core",
                        senses=[CuratedSense(id="1", pos="n", gloss="flower", tier="core")],
                    )
                ],
            )
        ]
    )
    bad_recs, bad_warns = validate_batch_response(bundles[:1], bad_resp, model="gemini-2.5-flash")
    assert bad_recs == []
    assert any("hallucinated" in w for w in bad_warns)


def test_postprocessing_and_validator_quality_gates(tmp_path: Path):
    # Test tier sorting, literary->rare demotion, single-reading core enforcement, verb classifier stripping
    bundles = load_target_headwords(REF_DB, only_headwords=["起来", "便宜", "诠释"])
    resp = BatchCurationResponse(
        headwords=[
            HeadwordCuration(
                simplified="起来",
                readings=[
                    ReadingCuration(
                        concept_key="lex:起来|起來|qi3 lai5",
                        reading_rank=1,
                        reading_tier="core",
                        classifiers=["个"],  # invalid on verb — should be stripped
                        senses=[
                            CuratedSense(id="1", pos="v", gloss="to stand up", tier="core"),
                            CuratedSense(id="2", pos="v", gloss="to rise up", tier="secondary"),
                            CuratedSense(id="3", pos="v", gloss="start of action", tier="core"),
                        ],
                    ),
                    ReadingCuration(
                        concept_key="lex:起来|起來|qi5 lai5",
                        reading_rank=2,
                        reading_tier="secondary",
                        senses=[CuratedSense(id="1", pos="part", gloss="upward verb suffix", tier="core")],
                    ),
                ],
            ),
            HeadwordCuration(
                simplified="便宜",
                readings=[
                    ReadingCuration(
                        concept_key="lex:便宜|便宜|pian2 yi5",
                        reading_rank=1,
                        reading_tier="core",
                        senses=[CuratedSense(id="1", pos="adj", gloss="cheap; inexpensive", tier="core")],
                    ),
                    ReadingCuration(
                        concept_key="lex:便宜|便宜|bian4 yi2",
                        reading_rank=2,
                        reading_tier="secondary",
                        senses=[
                            CuratedSense(
                                id="1", pos="adj", gloss="convenient; expedient", tier="secondary", tags=["literary"]
                            )
                        ],
                    ),
                ],
            ),
            HeadwordCuration(
                simplified="诠释",
                readings=[
                    ReadingCuration(
                        concept_key="lex:诠释|詮釋|quan2 shi4",
                        reading_rank=1,
                        reading_tier="secondary",  # single-reading modern word -> promoted to core
                        senses=[CuratedSense(id="1", pos="v", gloss="to interpret; to expound", tier="core")],
                    )
                ],
            ),
        ]
    )
    recs, warns = validate_batch_response(bundles, resp, model="gemini-3.5-flash-lite")
    assert warns == []
    by_ck = {r["concept_key"]: r for r in recs}

    # 起来: tiers sorted core, core, secondary; verb classifier stripped
    qilai = by_ck["lex:起来|起來|qi3 lai5"]
    assert [s["tier"] for s in qilai["senses"]] == ["core", "core", "secondary"]
    assert "classifiers" not in qilai

    # 便宜 biàn yí: literary sense demoted to rare -> reading_tier demoted to rare (NOT promoted to core!)
    bianyi = by_ck["lex:便宜|便宜|bian4 yi2"]
    assert bianyi["reading_tier"] == "rare"
    assert bianyi["senses"][0]["tier"] == "rare"

    # 诠释: single-reading modern word promoted to reading_tier='core'
    assert by_ck["lex:诠释|詮釋|quan2 shi4"]["reading_tier"] == "core"

    # Validator quality gate: polyphone bleed detector catches Sun Tzu leaked onto sun1 zi5
    bleed_jsonl = tmp_path / "bleed.jsonl"
    append_curated_records(
        bleed_jsonl,
        [
            {
                "concept_key": "lex:孙子|孫子|sun1 zi5",
                "simplified": "孙子",
                "reading_rank": 1,
                "reading_tier": "core",
                "pos": "n",
                "senses": [
                    {"id": "1", "pos": "n", "gloss": "grandson", "tier": "core"},
                    {"id": "2", "pos": "propn", "gloss": "Sun Tzu; The Art of War", "tier": "core"},
                ],
            },
            {
                "concept_key": "lex:孙子|孫子|sun1 zi3",
                "simplified": "孙子",
                "reading_rank": 2,
                "reading_tier": "secondary",
                "pos": "propn",
                "senses": [
                    {"id": "1", "pos": "propn", "gloss": "Sun Tzu; The Art of War", "tier": "core"},
                ],
            },
        ],
    )
    rep = validate_curated_senses(bleed_jsonl, REF_DB)
    assert "孙子" in rep.flagged_headwords
    assert any("polyphone bleed" in w for w in rep.warnings)


def test_quota_ledger_enforces_rpd_and_persists(tmp_path: Path):
    ledger_path = tmp_path / "ledger.json"
    ledger = QuotaLedger(ledger_path, model="gemini-2.5-flash", max_rpd=2, rpm=10, tpm=100_000)
    assert ledger.remaining_rpd() == 2

    ledger.wait_for_slot(estimated_tokens=1000)
    ledger.record_success(
        prompt_tokens=800,
        output_tokens=400,
        thoughts_tokens=0,
        total_tokens=1200,
        headwords=4,
        lexemes=6,
    )
    assert ledger.remaining_rpd() == 1

    # Reload from disk to verify persistence across sessions
    ledger2 = QuotaLedger(ledger_path, model="gemini-2.5-flash", max_rpd=2, rpm=10, tpm=100_000)
    assert ledger2.remaining_rpd() == 1
    ledger2.record_success(
        prompt_tokens=900,
        output_tokens=450,
        thoughts_tokens=0,
        total_tokens=1350,
        headwords=4,
        lexemes=5,
    )
    assert ledger2.remaining_rpd() == 0

    with pytest.raises(QuotaExhaustedError):
        ledger2.wait_for_slot(estimated_tokens=1000)

    assert _is_daily_quota_error("Quota exceeded for GenerateRequestsPerDayPerProjectPerModel")
    assert not _is_daily_quota_error("Quota exceeded for GenerateRequestsPerMinutePerProjectPerModel")
    # Ensure QuotaExhaustedError and TransientServiceError are disjoint from BatchContentError
    assert not issubclass(QuotaExhaustedError, BatchContentError)
    assert not issubclass(TransientServiceError, BatchContentError)


def test_stage_c_example_validator():
    assert check_example_sentence(
        simplified="花",
        pinyin_num="hua1",
        sentence_zh="我花了一个小时做饭。",
    ) == []
    assert check_example_sentence(
        simplified="帮忙",
        pinyin_num="bang1 mang2",
        sentence_zh="谢谢你帮了我一个大忙。",
        is_separable=True,
        separable_split_idx=1,
    ) == []
    # Multi-occurrence polyphone: sentence with BOTH hái and huán should pass for huán
    assert check_example_sentence(
        simplified="还",
        pinyin_num="huan2",
        sentence_zh="我还没还钱。",
    ) == []
    # Polyphone mismatch: using hái-only sentence for huán should flag warning
    issues = check_example_sentence(
        simplified="还",
        pinyin_num="huan2",
        sentence_zh="他还没来。",
    )
    assert any("polyphone" in msg for msg in issues)

    # Pinyin-vs-zh alignment catches dropped syllables, zh typos, and tone-number leaks
    assert check_pinyin_alignment("外面还在下雨。", "Wàimiàn hái zài xiàyǔ.") == []
    assert any("mismatch" in m for m in check_pinyin_alignment("气球慢慢地向向上飘去。", "Qìqiú mànmàn de xiàng shàng piāo qù."))
    assert any("mismatch" in m for m in check_pinyin_alignment("产品质量非常好。", "Chǎnpǐn zhìliàng hěn hǎo."))
    assert any("tone-number" in m for m in check_pinyin_alignment("外面在下雨。", "Wai4mian4 zai4 xia4yu3."))


def test_stage_c_pipeline_targets_validation_and_staleness(tmp_path: Path):
    # 1. Schema must be $ref-free for Gemini responseJsonSchema
    schema = build_dereferenced_json_schema(BatchExampleResponse)
    dumped = json.dumps(schema)
    assert '"$ref"' not in dumped
    assert '"$defs"' not in dumped

    # 2. Build a mini Stage B senses file with core, secondary, rare, and a rare reading
    senses_path = tmp_path / "curated_senses.jsonl"
    append_curated_records(
        senses_path,
        [
            {
                "concept_key": "lex:还|還|hai2",
                "simplified": "还",
                "reading_rank": 1,
                "reading_tier": "core",
                "pos": "adv",
                "senses": [
                    {"id": "1", "pos": "adv", "gloss": "still; yet", "tier": "core"},
                    {"id": "2", "pos": "adv", "gloss": "also; in addition", "tier": "secondary"},
                    {"id": "3", "pos": "adv", "gloss": "archaic usage", "tier": "rare", "tags": ["archaic"]},
                ],
            },
            {
                "concept_key": "lex:便宜|便宜|bian4 yi2",
                "simplified": "便宜",
                "reading_rank": 2,
                "reading_tier": "rare",
                "pos": "adj",
                "senses": [
                    {"id": "1", "pos": "adj", "gloss": "convenient", "tier": "rare", "tags": ["literary"]},
                ],
            },
        ],
    )

    bundles = load_example_targets(REF_DB, senses_path, scope="all")
    # Rare reading (便宜 biàn yí) and rare sense (#3 on 还) must be excluded
    assert len(bundles) == 1
    assert bundles[0].concept_key == "lex:还|還|hai2"
    assert [s.sense_id for s in bundles[0].senses] == ["1", "2"]
    prompt = build_example_prompt(bundles)
    assert "lex:还|還|hai2" in prompt
    assert "sense_id=`1`" in prompt
    assert "sense_id=`2`" in prompt

    batches = build_example_batches(bundles, batch_size=20)
    assert len(batches) == 1

    # 3. Validate clean batch response + bad missing-word example
    resp = BatchExampleResponse(
        examples=[
            GeneratedExample(
                concept_key="lex:还|還|hai2",
                sense_id="1",
                zh="外面还在下雨。",
                pinyin="Wàimiàn hái zài xiàyǔ.",
                en="It is still raining outside.",
            ),
            GeneratedExample(
                concept_key="lex:还|還|hai2",
                sense_id="2",
                zh="我买了苹果，还买了香蕉。",
                pinyin="Wǒ mǎile píngguǒ, hái mǎile xiāngjiāo.",
                en="I bought apples and also bought bananas.",
            ),
        ]
    )
    recs, warns = validate_example_batch(batches[0], resp, model="gemini-3.1-flash-lite")
    assert warns == []
    assert len(recs) == 2

    ex_path = tmp_path / "curated_examples.jsonl"
    append_example_records(ex_path, recs)
    append_example_records(ex_path, recs[:1])  # intentional dup
    assert canonicalize_examples_jsonl(ex_path) == 2

    rep = validate_curated_examples(ex_path, senses_path, REF_DB)
    assert rep.total_records == 2
    assert rep.errors == []
    assert rep.warnings == []

    # 4. Up-to-date check & stale-sense detection when Stage B gloss changes
    existing = load_existing_examples(ex_path)
    pending, up_to_date, stale = filter_pending_bundles(bundles, existing)
    assert pending == []
    assert up_to_date == 2
    assert stale == 0

    # Simulate Stage B refining sense #2's gloss
    bundles[0].senses[1].gloss = "in addition; furthermore"
    pending2, up2, stale2 = filter_pending_bundles(bundles, existing)
    assert up2 == 1
    assert stale2 == 1
    assert len(pending2) == 1
    assert [s.sense_id for s in pending2[0].senses] == ["2"]

    # Reject example missing target word
    bad_resp = BatchExampleResponse(
        examples=[
            GeneratedExample(
                concept_key="lex:还|還|hai2",
                sense_id="1",
                zh="今天天气很好。",
                pinyin="Jīntiān tiānqì hěn hǎo.",
                en="The weather is nice today.",
            )
        ]
    )
    bad_recs, bad_warns = validate_example_batch(batches[0], bad_resp, model="gemini-3.1-flash-lite")
    assert bad_recs == []
    assert any("not found" in w for w in bad_warns)
