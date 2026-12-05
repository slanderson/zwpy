"""Tests for zwpy.canon concept_key and pinyin canonicalization."""

from zwpy.canon import (
    canon_pinyin,
    detect_proper_sense_tag,
    extract_hanzi,
    is_hanzi,
    make_char_key,
    make_gram_key,
    make_lex_key,
    pinyin_num_to_marked,
    pinyin_plain_and_spaced,
)


def test_canon_pinyin_normalizes_umlaut_case_and_mixed_script():
    assert canon_pinyin("nu:3") == "nv3"
    assert canon_pinyin("nü3") == "nv3"
    assert canon_pinyin("lü4 cha2") == "lv4 cha2"
    assert canon_pinyin("Dong1 xi5") == "dong1 xi5"
    assert canon_pinyin("san1 D da3 yin4") == "san1 d da3 yin4"
    assert canon_pinyin("r5") == "r5"
    assert canon_pinyin("bāng∥máng") == "bang1 mang2"
    assert canon_pinyin("chū∥·lái") == "chu1 lai2"


def test_pinyin_num_to_marked_and_plain():
    assert pinyin_num_to_marked("nv3") == "nǚ"
    assert pinyin_num_to_marked("lv4 cha2") == "lǜ chá"
    assert pinyin_num_to_marked("dong1 xi5") == "dōng xi"
    assert pinyin_num_to_marked("tu2 shu1 guan3") == "tú shū guǎn"
    assert pinyin_plain_and_spaced("tu2 shu1 guan3") == ("tushuguan", "tu shu guan")
    assert pinyin_plain_and_spaced("nv3 ren2") == ("nvren", "nv ren")


def test_concept_keys_and_proper_collision_tags():
    assert make_char_key("爱") == "char:爱"
    assert make_lex_key("女", "女", "nu:3") == "lex:女|女|nv3"
    assert make_lex_key("丁", "丁", "Ding1", sense_tag="surname") == "lex:丁|丁|ding1#surname"
    assert make_gram_key("1", 2) == "gram:hsk30-L1-002"
    assert detect_proper_sense_tag("Ding1", ["surname Ding"]) == "surname"
    assert detect_proper_sense_tag("Zhong1 guo2", ["China"]) == "proper"
    assert detect_proper_sense_tag("ding1", ["male adult"]) is None


def test_hanzi_extraction_skips_mixed_script():
    assert is_hanzi("爱")
    assert not is_hanzi("D")
    assert not is_hanzi("3")
    assert extract_hanzi("3D打印机") == ["打", "印", "机"]
