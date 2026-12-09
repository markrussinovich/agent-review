from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "analyzer"))
from language_adapters import AdapterUnavailable, AnalysisSnapshot
from node_adapter import NODE_ADAPTER, NodeAdapter
from node_packages import package_diff, parse_locked_packages, parse_packages
from review_model import ReviewModel


def snapshot(baseline=None, current=None, historical=True, use_cache=True):
    return AnalysisSnapshot(Path("."), baseline or {}, current or {}, None, historical, use_cache)


def encode(value):
    return json.dumps(value).encode()


class NodePackageTests(unittest.TestCase):
    def test_lock_v2_and_v3_runtime_dev_optional_scoped_alias_workspace_versions(self):
        for version in (2, 3):
            files = {
                "package.json": encode({
                    "dependencies": {"@scope/runtime": "^1", "workspace": "workspace:*", "alias": "npm:actual@^3"},
                    "devDependencies": {"tool": "~2"}, "optionalDependencies": {"native": "^4"},
                }),
                "package-lock.json": encode({"lockfileVersion": version, "packages": {
                    "": {}, "node_modules/@scope/runtime": {"version": "1.2.3"},
                    "node_modules/tool": {"version": "2.0.1", "dev": True},
                    "node_modules/native": {"version": "4.0.0", "optional": True},
                    "node_modules/alias": {"version": "3.2.1", "name": "actual"},
                    "node_modules/workspace": {"link": True, "resolved": "packages/workspace"},
                    "packages/workspace": {"name": "workspace", "version": "0.1.0"},
                }}),
            }
            warnings = []
            packages = {item["name"]: item for item in parse_packages(files, warnings)}
            self.assertEqual(warnings, [])
            self.assertEqual(packages["@scope/runtime"]["resolved_version"], "1.2.3")
            self.assertEqual(packages["tool"]["group"], "dev")
            self.assertEqual(packages["native"]["group"], "optional")
            self.assertEqual(packages["workspace"]["resolved_version"], "0.1.0")
            self.assertTrue(packages["workspace"]["workspace"])
            self.assertTrue(packages["workspace"]["workspace_link"])
            self.assertTrue(packages["workspace"]["local"])
            self.assertEqual(packages["actual"]["import_name"], "alias")
            self.assertTrue(all(item["ecosystem"] == "npm" and item["id"] == f"package:npm:{item['name']}"
                                for item in packages.values()))

    def test_nested_lock_resolution_prefers_nearest_installed_version(self):
        files = {
            "packages/app/package.json": encode({"dependencies": {"demo": "^2"}}),
            "package-lock.json": encode({"lockfileVersion": 3, "packages": {
                "node_modules/demo": {"version": "1.0.0"},
                "packages/app/node_modules/demo": {"version": "2.0.0"},
            }}),
        }
        self.assertEqual(parse_packages(files)[0]["resolved_version"], "2.0.0")

    def test_ranges_unsupported_locks_and_invalid_json_are_explicit_unknowns(self):
        warnings = []
        packages = parse_packages({
            "package.json": encode({"dependencies": {"ranged": "^1.0.0", "pinned": "1.2.3"}}),
            "package-lock.json": encode({"lockfileVersion": 1}),
            "pnpm-lock.yaml": b"irrelevant", "nested/package.json": b"{bad",
        }, warnings)
        by_name = {item["name"]: item for item in packages}
        self.assertIsNone(by_name["ranged"]["resolved_version"])
        self.assertEqual(by_name["pinned"]["resolved_version"], "1.2.3")
        self.assertTrue(any("unsupported package-lock" in message for message in warnings))
        self.assertTrue(any("unsupported Node lockfile" in message for message in warnings))
        self.assertTrue(any("invalid Node" in message for message in warnings))

    def test_declaration_spans_point_to_dependency_key_not_repeated_package_text(self):
        text = '{\n  "description": "demo",\n  "dependencies": {\n    "demo": "^1"\n  },\n  "devDependencies": {"demo": "2.0.0"}\n}'
        packages = parse_packages({"package.json": text.encode()})
        for package in packages:
            line = text.splitlines()[package["line"] - 1]
            self.assertEqual(line[package["start_column"]:package["end_column"]], "demo")
        self.assertEqual({item["line"] for item in packages}, {4, 6})

    def test_lock_only_version_changes_are_not_silently_lost(self):
        manifest = {"package.json": encode({"dependencies": {"demo": "^1"}})}
        def files(version):
            return {**manifest, "package-lock.json": encode({"lockfileVersion": 3, "packages": {
                "node_modules/demo": {"version": version},
            }})}
        change = package_diff(parse_packages(files("1.0.0")), parse_packages(files("1.1.0")))[0]
        self.assertEqual(change["kind"], "version_changed")
        self.assertEqual(change["resolved_after"], "1.1.0")

    def test_transitive_lock_only_changes_are_first_class_package_changes(self):
        def files(axios, source_map):
            return {
                "package.json": encode({"dependencies": {"axios": "^1"}}),
                "package-lock.json": encode({"lockfileVersion": 3, "packages": {
                    "": {"dependencies": {"axios": "^1"}},
                    "node_modules/axios": {"version": axios},
                    "node_modules/source-map-js": {"version": source_map, "dev": True},
                    "node_modules/postcss": {
                        "version": "8.5.25",
                        "dependencies": {"source-map-js": "^1.2.1"},
                    },
                }}),
            }
        adapter = NodeAdapter()
        dependencies = adapter.dependencies(snapshot(
            baseline=files("1.18.1", "1.2.1"),
            current=files("1.20.0", "1.2.2"),
        ), [])
        self.assertEqual({item["name"] for item in dependencies["changes"]}, {"axios", "source-map-js"})
        transitive = next(item for item in dependencies["current"] if item["name"] == "source-map-js")
        self.assertEqual(transitive["group"], "transitive")
        self.assertEqual(transitive["resolved_version"], "1.2.2")
        self.assertTrue(transitive["transitive"])
        self.assertEqual(transitive["source"], "package-lock.json")
        self.assertGreater(transitive["line"], 0)
        self.assertEqual(transitive["required_by"][0]["name"], "postcss")
        self.assertEqual(transitive["required_by"][0]["version"], "8.5.25")
        self.assertGreater(transitive["required_by"][0]["line"], 0)

    def test_ambiguous_transitive_locked_versions_are_not_misreported(self):
        warnings = []
        packages = parse_locked_packages({
            "package-lock.json": encode({"lockfileVersion": 3, "packages": {
                "node_modules/demo": {"version": "1.0.0"},
                "node_modules/parent/node_modules/demo": {"version": "2.0.0"},
            }}),
        }, warnings)
        self.assertEqual(packages, [])
        self.assertTrue(any("multiple locked versions" in warning for warning in warnings))

    def test_workspace_and_local_declarations_cannot_be_mistaken_for_registry_packages(self):
        files = {
            "package.json": encode({"workspaces": ["packages/*"], "dependencies": {
                "private-workspace": "^1", "local-file": "file:../local", "explicit": "workspace:*",
                "public-registry": "^2",
            }}),
            "packages/private/package.json": encode({"name": "private-workspace",
                                                     "version": "1.0.0", "private": True}),
        }
        packages = {item["name"]: item for item in parse_packages(files)}
        self.assertTrue(packages["private-workspace"]["local"])
        self.assertTrue(packages["private-workspace"]["workspace_link"])
        self.assertTrue(packages["private-workspace"]["private"])
        self.assertTrue(packages["local-file"]["local"])
        self.assertTrue(packages["explicit"]["workspace_link"])
        self.assertFalse(packages["public-registry"].get("local", False))
        self.assertIsNone(packages["public-registry"]["resolved_version"])


class NodeAdapterTests(unittest.TestCase):
    def test_activation_is_lazy_and_claims_only_node_inputs(self):
        adapter = NodeAdapter()
        with patch("node_adapter.subprocess.run") as process:
            for name in ("x.js", "x.ts", "x.jsx", "x.tsx", "x.cjs", "x.mjs", "x.mts", "x.cts",
                         "package.json", "package-lock.json", "packages/p/package.json", "tsconfig.build.json"):
                self.assertTrue(adapter.applies({name}), name)
            self.assertFalse(adapter.applies({"x.py", "README.md", "pyproject.toml"}))
            self.assertFalse(adapter.applies({"main.py", ".agent-review/tests/run.mjs",
                                              "node_modules/demo/index.js", ".git/hooks/setup.js"}))
            self.assertFalse(adapter.applies({"main.py", ".agent-review-node-tests-123/run.mjs",
                                              ".node-runner-fixture-123/package.json",
                                              ".coverage-import-fixture-123/source.ts"}))
            process.assert_not_called()

    def test_compiler_invocation_reports_elapsed_heartbeats_while_work_continues(self):
        adapter = NodeAdapter()
        adapter.heartbeat_seconds = 0.01
        updates = []

        def delayed(*_args, **_kwargs):
            time.sleep(0.035)
            return subprocess.CompletedProcess([], 0, "{}", "")

        with patch("node_adapter.shutil.which", return_value="node"), patch(
            "node_adapter.subprocess.run", side_effect=delayed
        ):
            self.assertEqual(adapter._invoke("node-compiler.mjs", {}, updates.append), {})

        self.assertGreaterEqual(len(updates), 1)
        self.assertEqual(updates, sorted(updates))

    def test_snapshot_graph_merges_without_rewriting_foreign_facts_and_serializes_model(self):
        current = {
            "package.json": encode({"dependencies": {"demo": "^1"}}),
            "base.ts": b"export class Base { value(){return 1} }",
            "app.ts": b'import {Base} from "./base.js"; import demo from "demo"; export class App extends Base { run(){return this.value()} }',
        }
        model = ReviewModel({})
        facts = NODE_ADAPTER.dependencies(snapshot(current=current), model.warnings)
        model.packages = facts
        sentinel = {"id": "foreign", "kind": "calls", "source": "x", "target": "y",
                    "confidence": "unresolved", "evidence_ids": []}
        model.edges.append(sentinel)
        events = []
        NODE_ADAPTER.scan(snapshot(current=current), model, facts, lambda *event: events.append(event))
        self.assertEqual(model.edges[0], sentinel)
        self.assertTrue(model.symbols, model.warnings)
        self.assertEqual(model.repository["node_loc"], 2)
        NODE_ADAPTER.resolve_package_usage(model, facts)
        self.assertEqual(facts["current"][0]["used_by"], ["app.ts:1"])
        serialized = model.to_dict()
        self.assertTrue(any(node["type"] == "class" for node in serialized["nodes"]))
        self.assertTrue(any(edge["type"] == "inherits" for edge in serialized["edges"]))
        self.assertTrue(events)

    def test_removed_usage_does_not_claim_current_package_usage(self):
        adapter = NodeAdapter()
        dependencies = {"current": [{"name": "demo"}]}
        model = ReviewModel({})
        model.evidence = [{"id": "e", "path": "old.ts", "line": 2}]
        model.edges = [{"kind": "uses_package", "target": "package:npm:demo",
                        "change": "removed", "evidence_ids": ["e"]}]
        adapter.resolve_package_usage(model, dependencies)
        self.assertEqual(dependencies["current"][0]["used_by"], [])

    def test_missing_compiler_propagates_to_transactional_orchestrator(self):
        adapter = NodeAdapter()
        model = ReviewModel({})
        model.symbols.append({"id": "foreign"})
        with patch.object(adapter, "_invoke", side_effect=AdapterUnavailable("missing typescript")):
            with self.assertRaisesRegex(AdapterUnavailable, "missing typescript"):
                adapter.scan(snapshot(current={"app.ts": b"export function run(){}"}), model, {}, lambda *_: None)
        self.assertEqual(model.symbols, [{"id": "foreign"}])
        self.assertEqual(model.warnings, [])

    def test_expected_helper_protocol_failures_are_typed(self):
        adapter = NodeAdapter()
        for output in ("not JSON", "[]"):
            with self.subTest(output=output), patch("node_adapter.shutil.which", return_value="node"), patch(
                "node_adapter.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output, "")
            ):
                with self.assertRaises(AdapterUnavailable):
                    adapter._invoke("node-compiler.mjs", {})

    def test_manifest_only_analysis_never_loads_the_compiler_or_coverage_process(self):
        adapter = NodeAdapter()
        saved = snapshot(current={"package.json": encode({"dependencies": {"demo": "1.0.0"}})})
        model = ReviewModel({})
        dependencies = adapter.dependencies(saved, model.warnings)
        self.assertTrue(adapter.applies(set(saved.current)))
        with patch.object(adapter, "_invoke") as invoke:
            adapter.scan(saved, model, dependencies, lambda *_: None)
            self.assertFalse(adapter.coverage(saved)["available"])
        invoke.assert_not_called()
        self.assertEqual(model.symbols, [])
        self.assertEqual(dependencies["current"][0]["resolved_version"], "1.0.0")
        self.assertEqual(model.repository["node_loc"], 0)

    def test_python_only_scan_does_not_add_node_loc_metadata(self):
        model = ReviewModel({"python_loc": 2})
        adapter = NodeAdapter()
        adapter.scan(snapshot(current={"main.py": b"def run():\n    return 1\n"}),
                     model, {}, lambda *_: None)
        self.assertEqual(model.repository, {"python_loc": 2})

    def test_no_cache_snapshot_is_forwarded_to_the_production_compiler_cli(self):
        adapter = NodeAdapter()
        saved = snapshot(current={"app.ts": b"export function run(){}"}, use_cache=False)
        with patch.object(adapter, "_invoke", return_value={}) as invoke:
            adapter.scan(saved, ReviewModel({}), {}, lambda *_: None)
        script, payload = invoke.call_args.args
        self.assertEqual(script, "node-compiler.mjs")
        self.assertIs(payload["use_cache"], False)
        self.assertIs(payload["include_cache_stats"], True)

    def test_compiler_payload_drops_binary_assets_but_keeps_text_and_sources(self):
        adapter = NodeAdapter()
        current = {"app.ts": b"export const nul = '\x00';", "tsconfig.json": b'{"extends": "./base.jsonc"}',
                   "base.jsonc": b"{}", "README.md": b"# demo", "docs/demo.mp4": b"\x00\x01" * 1024,
                   "public/logo.png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"}
        with patch.object(adapter, "_invoke", return_value={}) as invoke:
            adapter.scan(snapshot(current=current), ReviewModel({}), {}, lambda *_: None)
        payload = invoke.call_args.args[1]
        self.assertEqual(set(payload["current"]), {"app.ts", "tsconfig.json", "base.jsonc", "README.md"})
        self.assertIn("\x00", payload["current"]["app.ts"])

    def test_extended_config_with_any_suffix_still_resolves_path_aliases(self):
        current = {
            "tsconfig.json": b'{"extends": "./base.jsonc", "include": ["src", "lib"]}',
            "base.jsonc": b'{\n  // aliases live in the shared config\n  "compilerOptions": {"module": "esnext", '
                          b'"moduleResolution": "bundler", "baseUrl": ".", "paths": {"@lib/*": ["lib/*"]}}\n}',
            "lib/util.ts": b"export function helper() { return 1; }",
            "src/app.ts": b'import { helper } from "@lib/util"; export function run() { return helper(); }',
            "docs/demo.mp4": b"\x00\x01" * 1024,
        }
        model = ReviewModel({})
        NODE_ADAPTER.scan(snapshot(current=current), model, {}, lambda *_: None)
        self.assertEqual({"imports", "calls"} - {edge["kind"] for edge in model.edges}, set(), model.warnings)
        self.assertFalse([warning for warning in model.warnings if "base.jsonc" in warning or "@lib/util" in warning])

    def test_compiler_payload_preserves_nul_in_json_and_all_source_suffixes_on_both_sides(self):
        adapter = NodeAdapter()
        sources = {f"src/file{suffix}": b"// \x00\r\nexport {};"
                   for suffix in (".ts", ".d.ts", ".mts", ".cts", ".d.mts", ".d.cts",
                                  ".js", ".jsx", ".tsx", ".mjs", ".cjs")}
        current = {**sources, "data.json": b'["\x00"]', "binary.bin": b"\x00\x01",
                   "late.bin": b"x" * 8001 + b"\x00", "README": b"plain\r\ntext"}
        with patch.object(adapter, "_invoke", return_value={}) as invoke:
            adapter.scan(snapshot(current, current), ReviewModel({}), {}, lambda *_: None)
        payload = invoke.call_args.args[1]
        expected = set(current) - {"binary.bin", "late.bin"}
        for side in ("baseline", "current"):
            self.assertEqual(set(payload[side]), expected)
            self.assertEqual(payload[side]["data.json"], '["\x00"]')

    def test_nul_in_inherited_config_comments_preserves_resolved_edges(self):
        for name, prefix in (("base.jsonc", b"// \x00\r\n"),
                             ("base.json5", b"\xef\xbb\xbf /* \x00 */\r\n"),
                             ("tsconfig.base", b" \t"),
                             ("base", b"/* \x00 */\n"),
                             ("spaced.config", b" " * 8001 + b"// \x00\n"),
                             ("unicode.config", "\u00a0// \x00\n".encode())):
            with self.subTest(name=name):
                current = {
                    "tsconfig.json": encode({"extends": f"./{name}", "files": ["app.ts", "lib/util.d.ts"]}),
                    name: prefix + b'{/* \x00 */"compilerOptions":{"module":"esnext","moduleResolution":"bundler",'
                                   b'"baseUrl":".","paths":{"@lib/*":["lib/*"]}}}',
                    "lib/util.d.ts": b"// \x00\r\nexport declare function helper(): number;",
                    "app.ts": b'import {helper} from "@lib/util"; export function run(){return helper()}',
                    "demo.mp4": b"\x00\x01" * 1024,
                }
                model = ReviewModel({})
                NODE_ADAPTER.scan(snapshot(current, current, use_cache=False), model, {}, lambda *_: None)
                self.assertEqual(model.warnings, [])
                for kind in ("imports", "calls"):
                    self.assertTrue(any(edge["kind"] == kind and edge["change"] == "unchanged"
                                        for edge in model.edges), model.edges)

    def test_coverage_delegate_receives_historical_snapshot_text_and_repository(self):
        adapter = NodeAdapter()
        expected = {"available": False, "files": [], "changed_lines": {}}
        current = {"a.ts": b"new", "coverage/sources.json": b"{}"}
        with patch.object(adapter, "_invoke", return_value=expected) as invoke:
            self.assertIs(adapter.coverage(snapshot({"a.ts": b"old"}, current)), expected)
        script, payload = invoke.call_args.args
        self.assertEqual(script, "node-coverage.mjs")
        self.assertEqual(payload, {"repo": ".", "baseline": {"a.ts": "old"},
                                   "current": {path: raw.decode() for path, raw in current.items()}, "historical": True})

    def test_missing_coverage_inputs_do_not_transfer_the_source_snapshot(self):
        adapter = NodeAdapter()
        with patch.object(adapter, "_invoke", side_effect=AssertionError("unnecessary snapshot transfer")):
            self.assertEqual(adapter.coverage(snapshot(current={"a.ts": b"source"})),
                             {"available": False, "files": [], "changed_lines": {}})

    def test_worktree_coverage_probes_live_reports_but_historical_coverage_never_does(self):
        adapter = NodeAdapter()
        saved = snapshot(current={"a.ts": b"source"}, historical=False)
        expected = {"available": True, "files": [], "changed_lines": {}}
        with patch("pathlib.Path.is_file", return_value=True), patch.object(adapter, "_invoke", return_value=expected) as invoke:
            self.assertIs(adapter.coverage(saved), expected)
            self.assertFalse(invoke.call_args.args[1]["historical"])
        with patch("pathlib.Path.is_file", side_effect=AssertionError("historical checkout read")), patch.object(adapter, "_invoke") as invoke:
            self.assertFalse(adapter.coverage(snapshot(current={"a.ts": b"source"}))["available"])
            invoke.assert_not_called()

    def test_real_coverage_cli_accepts_stdin_snapshot_without_live_reports(self):
        report = NODE_ADAPTER.coverage(snapshot(current={"app.ts": b"export function run(){}"}))
        self.assertFalse(report["available"])
        self.assertEqual(report["files"], [])
        self.assertFalse(report.get("warnings"), report)


if __name__ == "__main__":
    unittest.main()
