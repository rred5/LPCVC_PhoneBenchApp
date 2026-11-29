import sys

import pytest

from phonebench import scoring
from phonebench.config import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "android"))
import run_accuracy_pilot as harness  # noqa: E402

RESPONSES = [
    '{"classification": "tampered"}',
    '{"classification": "tampered", "classification": "real"}',
    "Real.",
    "The image shows no signs of manipulation.",
    "This photo appears to be AI-generated.",
    "Looking closely at the shadows. However, I believe it has been doctored.",
    "I cannot tell.",
    "",
    "It isn't fake; it's an authentic photograph.",
    "To determine whether this image is real, synthetic, or tampered, I will look at the lighting. The shadows suggest it was edited.",
    "I cannot determine whether the image is tampered.",
    "The image is not real. It shows clear signs of AI generation.",
    "The image looks as if it was edited.",
    "This photo is real and authentic.",
]

LENIENT = {
    # The prompt's options echoed back are not a verdict; the conclusion is.
    "To determine whether this image is real, synthetic, or tampered, I will look at the lighting. The shadows suggest it was edited.": "tampered",
    "Can you identify if this image is real, full synthetic, or tampered? Looking closely, the hand was pasted in and the edges are altered.": "tampered",
    "Is it real or tampered? It is real.": "real",
    # Without "real" in the list it is a verdict: manipulated, either way.
    "This image is likely synthetic or tampered.": "synthetic",
    # Doubt is not a verdict, and is not "real" either.
    "I cannot determine whether the image is tampered.": None,
    "It is hard to tell if it's real, but the sky looks edited.": "tampered",
    "The image is not real. It shows clear signs of AI generation.": "synthetic",
    "This is a deepfake.": "synthetic",
    "The face was inpainted.": "tampered",
    # Unchanged behavior.
    "The image looks as if it was edited.": "tampered",
    "This photo is real and authentic.": "real",
    "The image shows no signs of manipulation.": "real",
    "There is no evidence that this is synthetic.": "real",
}


@pytest.mark.parametrize(("response", "expected"), LENIENT.items())
def test_lenient_verdicts(response, expected):
    assert scoring.lenient_classification(response) == expected


@pytest.mark.parametrize("response", RESPONSES)
def test_matches_the_harness(response):
    assert scoring.strict_classification(response) == harness.strict_classification(response)
    assert scoring.lenient_classification(response) == harness.lenient_classification(response)
    for label in ("real", "synthetic", "tampered"):
        assert scoring.binary_fields(scoring.lenient_classification(response), label) == harness.binary_fields(
            harness.lenient_classification(response), label
        )


def test_score_fields():
    result = scoring.score("The image shows no signs of manipulation.", "real")
    assert result["predicted_label"] is None and not result["classification_valid"]
    assert result["diagnostic_label"] == "real" and result["diagnostic_correct"]
    assert result["binary_correct"]
