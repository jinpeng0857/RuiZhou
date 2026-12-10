"""验证总调度脚本的阶段选择与参数转发。"""

import pytest

from scripts import build_chunks, clean_layouts, index_chunks
from scripts import parse_pdfs, run_pipeline


def test_all_runs_parse_clean_chunk_and_index_stages(monkeypatch):
    calls = []
    stage_modules = [parse_pdfs, clean_layouts, build_chunks, index_chunks]

    def record_stage(stage):
        def run(argv):
            calls.append((stage, argv))
            return 0
        return run

    for stage in stage_modules:
        monkeypatch.setattr(stage, "main", record_stage(stage))

    assert run_pipeline.main(["--stage", "all"]) == 0
    assert [stage for stage, _ in calls] == [parse_pdfs, clean_layouts,
                                            build_chunks, index_chunks]


def test_pipeline_rejects_removed_vision_options():
    for removed_args in (
        ["--stage", "vision"],
        ["--include-vision-overlay"],
        ["--model", "vlm"],
    ):
        with pytest.raises(SystemExit):
            run_pipeline.main(removed_args)


def test_pipeline_forwards_image_enhancement_settings_to_chunks(monkeypatch):
    calls = []
    monkeypatch.setattr(build_chunks, "main", lambda argv: calls.append(argv) or 0)

    assert run_pipeline.main([
        "--stage", "chunks", "--enhancement-upscale-threshold", "1300",
        "--enhancement-upscale-factor", "3", "--enhancement-contrast", "1.3",
        "--enhancement-brightness", "1.15", "--enhancement-sharpen-radius", "1.6",
        "--enhancement-sharpen-percent", "170", "--enhancement-sharpen-threshold", "4",
    ]) == 0

    forwarded = calls[0]
    assert forwarded[forwarded.index("--enhancement-upscale-threshold") + 1] == "1300"
    assert forwarded[forwarded.index("--enhancement-contrast") + 1] == "1.3"
    assert forwarded[forwarded.index("--enhancement-sharpen-percent") + 1] == "170"


def test_pipeline_no_longer_accepts_the_removed_evaluation_stage():
    with pytest.raises(SystemExit):
        run_pipeline.main(["--stage", "evaluate"])


def test_pipeline_forwards_config_only_to_parse_and_clean(monkeypatch, tmp_path):
    calls = {}

    def record_stage(stage):
        def run(argv):
            calls[stage] = argv
            return 0
        return run

    for stage in (parse_pdfs, clean_layouts, build_chunks, index_chunks):
        monkeypatch.setattr(stage, "main", record_stage(stage))

    config_path = str(tmp_path / "custom.yaml")
    assert run_pipeline.main(["--stage", "all", "--config", config_path]) == 0
    for stage in (parse_pdfs, clean_layouts):
        argv = calls[stage]
        assert argv[argv.index("--config") + 1] == config_path
    for stage in (build_chunks, index_chunks):
        assert "--config" not in calls[stage]


def test_pipeline_requires_cleaned_and_skips_business_version_for_index(monkeypatch):
    calls = {}

    def record_stage(stage):
        def run(argv):
            calls[stage] = argv
            return 0
        return run

    for stage in (parse_pdfs, clean_layouts, build_chunks, index_chunks):
        monkeypatch.setattr(stage, "main", record_stage(stage))

    assert run_pipeline.main(["--stage", "all", "--business-version", "v2026"]) == 0
    assert "--require-cleaned" in calls[build_chunks]
    for stage in (parse_pdfs, clean_layouts, build_chunks):
        argv = calls[stage]
        assert argv[argv.index("--business-version") + 1] == "v2026"
    assert "--business-version" not in calls[index_chunks]


def test_pipeline_stage_reports_invalid_config_without_outputs(tmp_path, capsys):
    cases = [
        (parse_pdfs, "pdf: ["),
        (clean_layouts, "cleaning: ["),
        (parse_pdfs, "- value"),
        (clean_layouts, "- value"),
        (parse_pdfs, "pdf: []"),
        (clean_layouts, "cleaning: []"),
        (parse_pdfs, "pdf: {routing: {known_complex_filenames: invalid}}"),
        (clean_layouts, "cleaning: {header_ratio: invalid}"),
    ]
    for idx, (stage, config_text) in enumerate(cases):
        case_dir = tmp_path / f"case_{idx}"
        case_dir.mkdir()
        (case_dir / "source.pdf").touch()
        config_path = case_dir / "invalid.yaml"
        config_path.write_text(config_text, encoding="utf-8")

        assert stage.main(["--data-dir", str(case_dir), "--config", str(config_path)]) == 1
        captured = capsys.readouterr()
        assert "ERROR: Operation failed (ValueError)" in captured.err
        assert str(config_path) not in captured.err
        assert not (case_dir / "interim").exists()
        assert not (case_dir / "cleaned").exists()
