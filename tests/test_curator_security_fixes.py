"""Security fixes for curator-scope PR #322 findings.

Tests cover:
1. P0 Path traversal in skill_split.join_split_skill (line 434)

Findings 2-4 (crash-recovery manifest trust, the shared idle move, the shared lock) covered code that
was deleted with the curator's shared rung on 2026-12-01 (Discord 1577551686237683752).
"""
import json
from pathlib import Path

import pytest

from agent.skill_split import join_split_skill


class TestPathTraversalProtection:
    """P0: join_split_skill must reject path traversal in manifest carves."""

    def test_rejects_parent_directory_traversal(self, tmp_path):
        """Manifest with ../ paths must be rejected."""
        skill_dir = tmp_path / "test-skill"
        skill_dir.mkdir()
        refs_dir = skill_dir / "references"
        refs_dir.mkdir()

        # Create a legitimate SKILL.md
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text(
            "---\nname: test\n---\n\n# Test\n\n<!-- split:ref-1 -->\n",
            encoding="utf-8",
        )

        # Create a malicious manifest with path traversal
        manifest = {
            "version": 1,
            "carves": [
                {
                    "slug": "ref-1",
                    "file": "../../../etc-passwd",
                    "title": "Evil",
                    "pointer": "<!-- split:ref-1 -->",
                }
            ],
        }
        manifest_path = refs_dir / ".split-manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        # Create the carve file
        carve_path = skill_dir / "../../../etc-passwd"
        carve_path.parent.mkdir(parents=True, exist_ok=True)
        carve_path.write_text("root:x:0:0", encoding="utf-8")

        # join_split_skill must reject path traversal
        with pytest.raises(RuntimeError, match="path traversal|outside skill"):
            join_split_skill(skill_dir)

        # The traversal file should not be deleted
        assert carve_path.exists()

    def test_rejects_absolute_paths(self, tmp_path):
        """Manifest with absolute paths must be rejected."""
        skill_dir = tmp_path / "test-skill"
        skill_dir.mkdir()
        refs_dir = skill_dir / "references"
        refs_dir.mkdir()

        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text(
            "---\nname: test\n---\n\n# Test\n\n<!-- split:ref-1 -->\n",
            encoding="utf-8",
        )

        # Absolute path in manifest
        evil_path = "/tmp/evil-file.txt"
        manifest = {
            "version": 1,
            "carves": [
                {
                    "slug": "ref-1",
                    "file": evil_path,
                    "title": "Evil",
                    "pointer": "<!-- split:ref-1 -->",
                }
            ],
        }
        manifest_path = refs_dir / ".split-manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        Path(evil_path).write_text("evil", encoding="utf-8")

        with pytest.raises(RuntimeError, match="absolute path|outside skill"):
            join_split_skill(skill_dir)

        # Cleanup
        try:
            Path(evil_path).unlink()
        except OSError:
            pass

    def test_rejects_symlink_escape(self, tmp_path):
        """Manifest using symlinks to escape skill_dir must be rejected."""
        skill_dir = tmp_path / "test-skill"
        skill_dir.mkdir()
        refs_dir = skill_dir / "references"
        refs_dir.mkdir()

        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text(
            "---\nname: test\n---\n\n# Test\n\n<!-- split:ref-1 -->\n",
            encoding="utf-8",
        )

        # Create a symlink that escapes
        outside = tmp_path / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        link = refs_dir / "evil-link.md"
        link.symlink_to(outside)

        manifest = {
            "version": 1,
            "carves": [
                {
                    "slug": "ref-1",
                    "file": "references/evil-link.md",
                    "title": "Evil",
                    "pointer": "<!-- split:ref-1 -->",
                }
            ],
        }
        manifest_path = refs_dir / ".split-manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        # Should reject symlink that resolves outside skill_dir
        with pytest.raises(RuntimeError, match="symlink|outside skill"):
            join_split_skill(skill_dir)

    def test_allows_legitimate_references(self, tmp_path):
        """Normal references/ carves should work."""
        skill_dir = tmp_path / "test-skill"
        skill_dir.mkdir()
        refs_dir = skill_dir / "references"
        refs_dir.mkdir()

        skill_md = skill_dir / "SKILL.md"
        pointer = "<!-- split:ref-1 -->"
        skill_md.write_text(
            f"---\nname: test\n---\n\n# Test\n\n{pointer}\n",
            encoding="utf-8",
        )

        # Legitimate carve
        carve_file = refs_dir / "good.md"
        carve_file.write_text("# Good content\n\nThis is fine.", encoding="utf-8")

        manifest = {
            "version": 1,
            "carves": [
                {
                    "slug": "ref-1",
                    "file": "references/good.md",
                    "title": "Good",
                    "pointer": pointer,
                }
            ],
        }
        manifest_path = refs_dir / ".split-manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        # Should succeed
        result = join_split_skill(skill_dir)
        assert result is True

        # Carve file should be deleted
        assert not carve_file.exists()
        # Content should be in SKILL.md
        content = skill_md.read_text(encoding="utf-8")
        assert "Good content" in content
