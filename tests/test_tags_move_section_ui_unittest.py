from __future__ import annotations

import unittest
from pathlib import Path


class TagsMoveSectionUiTest(unittest.TestCase):
    def test_move_marks_dirty_and_does_not_refresh_remote_preview(self) -> None:
        path = (Path(__file__).resolve().parents[1] / 'app/templates/tags.html')
        src = path.read_text(encoding='utf-8')

        start = src.find('function moveTagToSection(')
        end = src.find('function renderSectionEditor(')
        self.assertGreater(start, -1)
        self.assertGreater(end, start)
        block = src[start:end]

        self.assertIn('markGroupDirty(', block)
        self.assertIn('renderLocalPreviewFromSections(', block)
        self.assertNotIn('refreshPreview()', block)

    def test_multi_select_mode_has_move_controls_and_handler(self) -> None:
        path = (Path(__file__).resolve().parents[1] / 'app/templates/tags.html')
        src = path.read_text(encoding='utf-8')

        self.assertIn('function moveSelectedTagsToSection(', src)
        self.assertIn('data-role="move-selected-section"', src)
        self.assertIn('data-role="move-selected"', src)
        self.assertIn('moveSelectedTagsToSection(sectionIndex', src)

    def test_multi_select_branch_does_not_auto_scroll(self) -> None:
        path = (Path(__file__).resolve().parents[1] / 'app/templates/tags.html')
        src = path.read_text(encoding='utf-8')
        start = src.find('if (isSectionSelectionMode(sectionIndex)) {')
        end = src.find('if (!selectedTag || selectedTag.sectionIndex !== sectionIndex) return;')
        self.assertGreater(start, -1)
        self.assertGreater(end, start)
        block = src[start:end]
        self.assertNotIn('scrollIntoView(', block)


if __name__ == '__main__':
    unittest.main()
