from datasets.utils.json import insert_json_field_path, json_encode_fields_in_json_lines, ujson_loads


def test_insert_json_field_path_collapses_overlapping_paths():
    json_field_paths = [["outer", "a"], ["outer", "b"]]
    insert_json_field_path(json_field_paths, ["outer"])

    original = {"outer": {"a": {"x": 1}, "b": {"y": 2}}}
    encoded = json_encode_fields_in_json_lines(b'{"outer":{"a":{"x":1},"b":{"y":2}}}', json_field_paths)

    assert json_field_paths == [["outer"]]
    assert ujson_loads(ujson_loads(encoded)["outer"]) == original["outer"]
