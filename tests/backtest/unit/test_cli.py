"""WP10 CLI 端到端测试：独立运行、校验、重放。

全部在本地文件系统上完成，不连接任何外部服务。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from nooshare_core.backtest.cli import build_parser, main


def _bar_payload(date, symbol, o, h, low, c, pre=None):
    return {
        "date": date, "symbol": symbol, "open": o, "high": h, "low": low, "close": c,
        "volume": 10000.0, "mark_price": c,
        "pre_close": pre if pre is not None else o, "exchange": "sh",
    }


def _fixture_payload():
    """注意：Mapping 形式下 bars 的每个日期必须映射到 {symbol: bar}，
    不是 bar 列表——列表形式只在顶层可迭代时才被 normalize_bars 接受。"""
    return {
        "run_id": "cli-run",
        "initial_cash": 1_000_000.0,
        "strategy_version": "v-cli",
        "data_version": "dv-cli",
        "bars": {
            "20240102": {"600519": _bar_payload(20240102, "600519", 10.0, 10.2, 9.9, 10.1)},
            "20240103": {"600519": _bar_payload(20240103, "600519", 10.1, 10.5, 10.05, 10.4)},
            "20240104": {"600519": _bar_payload(20240104, "600519", 10.4, 10.8, 10.35, 10.7)},
        },
        "decisions": {
            "20240102": {"weights": {"600519": 0.5}},
            "20240103": {"weights": {"600519": 0.6}},
        },
    }


def _write(path: Path, payload) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class TestCliRun:
    def test_run_produces_result_and_fingerprint(self, tmp_path, capsys):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        rc = main(["run", "--input", str(inp), "--output-dir", str(out)])
        assert rc == 0
        assert (out / "result.json").exists()
        fp = json.loads((out / "fingerprint.json").read_text(encoding="utf-8"))
        assert fp["output_hash"]
        assert fp["fingerprint"]["run_id"] == "cli-run"
        captured = capsys.readouterr()
        assert "output_hash:" in captured.out

    def test_run_with_report(self, tmp_path):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        rc = main(["run", "--input", str(inp), "--output-dir", str(out), "--report"])
        assert rc == 0
        assert (out / "report.html").exists()
        assert (out / "report.html").stat().st_size > 0

    def test_run_rejects_minute_resolution_json(self, tmp_path, capsys):
        payload = _fixture_payload()
        payload["resolution"] = "minute"
        inp = _write(tmp_path / "in.json", payload)
        rc = main(["run", "--input", str(inp), "--output-dir", str(tmp_path / "o")])
        assert rc == 2
        assert "jsonl" in capsys.readouterr().err


class TestCliVerify:
    def test_verify_passes_on_clean_result(self, tmp_path, capsys):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        main(["run", "--input", str(inp), "--output-dir", str(out)])
        capsys.readouterr()
        rc = main(["verify", "--result", str(out / "result.json")])
        assert rc == 0
        captured = capsys.readouterr()
        assert "[PASS] cash_conservation" in captured.out
        assert "全部通过" in captured.out

    def test_verify_writes_json_report(self, tmp_path):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        main(["run", "--input", str(inp), "--output-dir", str(out)])
        report_path = tmp_path / "v.json"
        rc = main(["verify", "--result", str(out / "result.json"),
                   "--json", str(report_path)])
        assert rc == 0
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["passed"] is True
        assert len(report["checks"]) == 13

    def test_verify_fails_on_tampered_result(self, tmp_path, capsys):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        main(["run", "--input", str(inp), "--output-dir", str(out)])
        # 篡改：注掉一笔无来源现金
        result = json.loads((out / "result.json").read_text(encoding="utf-8"))
        result["ledger"].append({
            "date": 20240104, "kind": "BUY", "symbol": "600519",
            "shares": 100, "cash_delta": -123456.0, "note": "forged",
        })
        tampered = tmp_path / "tampered.json"
        tampered.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        capsys.readouterr()
        rc = main(["verify", "--result", str(tampered)])
        assert rc == 1
        assert "校验失败" in capsys.readouterr().err


class TestCliReplay:
    def test_replay_identical(self, tmp_path, capsys):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        main(["run", "--input", str(inp), "--output-dir", str(out)])
        capsys.readouterr()
        rc = main(["replay", "--input", str(inp), "--output-dir", str(out)])
        assert rc == 0
        assert "REPLAY OK" in capsys.readouterr().out

    def test_replay_detects_input_change(self, tmp_path, capsys):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        main(["run", "--input", str(inp), "--output-dir", str(out)])

        # 改输入后重放：输出必然不同
        changed = _fixture_payload()
        changed["decisions"]["20240102"] = {"weights": {"600519": 0.9}}
        inp2 = _write(tmp_path / "in2.json", changed)
        capsys.readouterr()
        rc = main(["replay", "--input", str(inp2), "--output-dir", str(out)])
        assert rc == 1
        assert "MISMATCH" in capsys.readouterr().err

    def test_replay_missing_baseline(self, tmp_path, capsys):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        rc = main(["replay", "--input", str(inp),
                   "--output-dir", str(tmp_path / "none")])
        assert rc == 2
        assert "找不到基准结果" in capsys.readouterr().err


class TestCliShowReport:
    def test_show(self, tmp_path, capsys):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        main(["run", "--input", str(inp), "--output-dir", str(out)])
        capsys.readouterr()
        rc = main(["show", "--result", str(out / "result.json")])
        assert rc == 0
        captured = capsys.readouterr()
        assert "run_id: cli-run" in captured.out
        assert "output_hash:" in captured.out

    def test_report(self, tmp_path):
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        main(["run", "--input", str(inp), "--output-dir", str(out)])
        target = tmp_path / "r.html"
        rc = main(["report", "--result", str(out / "result.json"),
                   "--output", str(target)])
        assert rc == 0
        assert target.exists()


class TestCliJsonlStreaming:
    def _records(self):
        recs = []
        for date, px in [(20240102, 10.0), (20240103, 10.4), (20240104, 10.7)]:
            stamp = (
                f"{date//10000}-{date//100%100:02d}-{date%100:02d}"
                "T15:00:00+08:00"
            )
            recs.append({
                "event_id": f"bar-{date}",
                "event_type": "bar",
                "symbol_id": "600519",
                "exchange": "sh",
                "trading_date": date,
                "event_timestamp": stamp,
                "available_at": stamp,
                "timestamp_precision": "date",
                "payload": {
                    "open": px, "high": px + 0.2, "low": px - 0.1,
                    "close": px + 0.1, "volume": 10000.0, "pre_close": px,
                },
            })
        return recs

    def test_jsonl_run_end_to_end(self, tmp_path):
        events = tmp_path / "events.jsonl"
        events.write_text(
            "\n".join(json.dumps(r) for r in self._records()) + "\n", encoding="utf-8"
        )
        decisions = _write(tmp_path / "dec.json", {
            "20240102": {"weights": {"600519": 0.5}},
            "20240103": {"weights": {"600519": 0.6}},
        })
        out = tmp_path / "out"
        rc = main(["run", "--input", str(events), "--decisions", str(decisions),
                   "--output-dir", str(out), "--run-id", "jsonl-e2e"])
        assert rc == 0
        assert (out / "result.json").exists()
        fp = json.loads((out / "fingerprint.json").read_text(encoding="utf-8"))
        assert fp["capability"]["execution_allowed"] is True
        assert fp["disclosure"]["market"]["source_id"] == "jsonl"

    def test_jsonl_requires_decisions(self, tmp_path, capsys):
        events = tmp_path / "events.jsonl"
        events.write_text(
            "\n".join(json.dumps(r) for r in self._records()) + "\n", encoding="utf-8"
        )
        rc = main(["run", "--input", str(events), "--output-dir", str(tmp_path / "o")])
        assert rc == 2
        assert "决策文件" in capsys.readouterr().err


class TestCliPortfolioArgs:
    """portfolio-run 的 --max-gap-up-pct 参数：默认关闭，显式传入为 float。"""

    def _parse(self, *extra: str):
        return build_parser().parse_args([
            "portfolio-run",
            "--strategy-run-id", "srun-x",
            "--backtest-run-id", "bt-x",
            "--initial-cash", "100000",
            *extra,
        ])

    def test_max_gap_up_pct_defaults_to_none(self) -> None:
        assert self._parse().max_gap_up_pct is None

    def test_max_gap_up_pct_is_parsed_as_float(self) -> None:
        args = self._parse("--max-gap-up-pct", "0.05")
        assert isinstance(args.max_gap_up_pct, float)
        assert args.max_gap_up_pct == 0.05

    def test_help_describes_the_flag(self, capsys) -> None:
        with pytest.raises(SystemExit):
            main(["portfolio-run", "--help"])
        assert "--max-gap-up-pct" in capsys.readouterr().out


class TestCliEntryPoint:
    def test_module_invocation_works(self, tmp_path):
        """真实入口（python -m）也必须可用，不只是函数调用。"""
        inp = _write(tmp_path / "in.json", _fixture_payload())
        out = tmp_path / "out"
        proc = subprocess.run(
            [sys.executable, "-m", "nooshare_core.backtest.cli",
             "run", "--input", str(inp), "--output-dir", str(out)],
            capture_output=True, text=True, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        assert (out / "result.json").exists()

    def test_help_lists_all_commands(self, capsys):
        with pytest.raises(SystemExit):
            main(["--help"])
        out = capsys.readouterr().out
        for cmd in ("run", "show", "verify", "replay", "report"):
            assert cmd in out