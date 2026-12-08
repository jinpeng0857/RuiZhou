"""PDF 页面文字归一化与字符错误率计算。"""
from __future__ import annotations

import unicodedata

from qy_rag.schemas.parsing_evaluation import CERMetrics


def normalize_text(text: str) -> str:
    """应用 NFC，并把连续空白折叠为一个空格、去掉两端空白。"""
    normalized_text = unicodedata.normalize("NFC", text)
    return " ".join(normalized_text.split())


def calculate_cer(reference_text: str, predicted_text: str) -> CERMetrics:
    """按字符级 Levenshtein 最短编辑路径计算 S、D、I 与 CER。"""
    reference = normalize_text(reference_text)
    predicted = normalize_text(predicted_text)
    if not reference:
        return CERMetrics(
            status="not_applicable",
            extra_output_characters=len(predicted),
        )
    substitutions, deletions, insertions = _edit_counts(reference, predicted)
    reference_characters = len(reference)
    return CERMetrics(
        status="ok",
        substitutions=substitutions,
        deletions=deletions,
        insertions=insertions,
        reference_characters=reference_characters,
        value=(substitutions + deletions + insertions) / reference_characters,
    )


def _edit_counts(reference: str, predicted: str) -> tuple[int, int, int]:
    previous = [(index, 0, 0, index) for index in range(len(predicted) + 1)]
    for reference_index, reference_character in enumerate(reference, 1):
        current = [(reference_index, 0, reference_index, 0)]
        for predicted_index, predicted_character in enumerate(predicted, 1):
            current.append(_best_edit(
                reference_character,
                predicted_character,
                previous[predicted_index - 1],
                previous[predicted_index],
                current[predicted_index - 1],
            ))
        previous = current
    _, substitutions, deletions, insertions = previous[-1]
    return substitutions, deletions, insertions


def _best_edit(
    reference_character: str,
    predicted_character: str,
    diagonal: tuple[int, int, int, int],
    above: tuple[int, int, int, int],
    left: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    if reference_character == predicted_character:
        return diagonal
    substitution = (diagonal[0] + 1, diagonal[1] + 1, diagonal[2], diagonal[3])
    deletion = (above[0] + 1, above[1], above[2] + 1, above[3])
    insertion = (left[0] + 1, left[1], left[2], left[3] + 1)
    return min(substitution, deletion, insertion, key=lambda edit: edit[0])

