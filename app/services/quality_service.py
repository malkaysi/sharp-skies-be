import cv2
import numpy as np


def score_frame(frame: np.ndarray) -> float:
    # float32 throughout: this collapses to a single score, so float64's extra
    # precision buys nothing but doubles every transient buffer's size.
    gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY).astype(np.float32)
    laplacian = cv2.Laplacian(gray, cv2.CV_32F).var()
    sobel_x = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    sobel_y = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    tenengrad = float(np.mean(sobel_x**2 + sobel_y**2))
    # Could we eventually use machine learning or something else to make this better?
    return 0.6 * laplacian + 0.4 * tenengrad


def select_indices(scores: list[float], top_percent: float = 0.0) -> list[int]:
    """Returns the indices of the best-scoring frames, best-first."""
    n = len(scores)
    order = sorted(range(n), key=lambda i: scores[i], reverse=True)

    if top_percent > 0.0:
        k = max(1, int(round(n * top_percent / 100.0)))
    else:
        sorted_scores = [scores[i] for i in order]
        k = _auto_select_count(sorted_scores)

    return order[:k]


def quality_curve(scores: list[float], points: int = 48) -> list[float]:
    """Scores sorted best-first, sampled down to at most `points` values and
    scaled so the best frame is 1.0 — small enough to keep on the job row
    and draw as the frontend's frame-quality chart.

    Sampling is even across the sorted list, so a cutoff at the first
    `frames_selected / frames_total` of the curve lines up with selection.
    """
    n = len(scores)
    if n == 0:
        return []
    # Plain floats: scores can be numpy float32, which neither JSON nor
    # boto3's DynamoDB serializer accepts.
    ranked = sorted((float(s) for s in scores), reverse=True)
    best = ranked[0]
    if n > points:
        ranked = [ranked[round(i * (n - 1) / (points - 1))] for i in range(points)]
    if best <= 0:
        return [0.0] * len(ranked)
    return [round(s / best, 3) for s in ranked]


def _auto_select_count(sorted_scores: list[float]) -> int:
    n = len(sorted_scores)
    min_k = max(1, int(n * 0.20))
    max_k = max(min_k + 1, int(n * 0.80))

    if n <= 2:
        return n

    arr = np.array(sorted_scores)
    diffs = arr[:-1] - arr[1:]
    elbow = int(np.argmax(diffs)) + 1

    return int(np.clip(elbow, min_k, max_k))
