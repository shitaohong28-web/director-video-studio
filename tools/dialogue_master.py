"""A bounded, sample-preserving fallback for high-crest-factor dialogue."""
import math
import re

CORRECTED = "t05-dialogue-post-v1"

LIMITED = "t05-dialogue-peak-v1"
GAIN = "t05-loudness-gain-v1"


def expected_gain(i, tp, *, limited):
    """Ceiling for the selected chain, shared by mastering and receipt checks."""
    return min(-14-i, (10 if limited else -2)-tp)


def recipe(i, tp, samples, *, allow_limiter):
    if not all(math.isfinite(v) for v in (i, tp)) or type(samples) is not int or samples <= 0:
        raise ValueError("invalid loudness measurement or sample clock")
    gain = expected_gain(i, tp, limited=False)
    version = GAIN
    limiter = ""
    if not -16 <= i + gain <= -12:
        if not allow_limiter or tp > 0 or not -34 <= i < -16:
            raise ValueError("insufficient peak headroom for a transparent constant-gain adjustment")
        # Reserve extra headroom for intersample peaks and lossy AAC coding.
        # No automatic makeup, latency is compensated, never pad a short decode.
        # Aim for -14 LUFS, but cap the level entering the limiter at +10 dBTP.
        # Leave at least 1 LU above the delivery floor before limiting. The
        # actual encoded track must still pass the independent loudness scan.
        gain = expected_gain(i, tp, limited=True)
        if i + gain < -15:
            raise ValueError("dialogue requires manual dynamics control")
        version = LIMITED
        limiter = f",alimiter=limit=0.63:attack=5:release=80:level=0:latency=1,atrim=end_sample={samples},asetpts=PTS-STARTPTS"
    graph = (f"[0:a:0]atrim=end_sample={samples},asetpts=PTS-STARTPTS,"
             f"volume={gain:.12f}dB:precision=double{limiter}[outa]")
    return {"version": version, "gain_db": gain, "filter": graph}


def correction(binding, samples, probe):
    """One retry from the parent for a small, measured shortfall, with peak reserve."""
    if (binding.get("version") != LIMITED or not verifies_limiter(binding, samples)
            or not isinstance(probe, dict) or set(probe) != {"input_i", "input_tp", "aac_sha256",
                                                           "receipt_sha256", "binding_sha256"}
            or any(not isinstance(probe[k], str) or not re.fullmatch("[a-f0-9]{64}", probe[k])
                   for k in ("aac_sha256", "receipt_sha256", "binding_sha256"))
            or any(type(probe[k]) not in (int, float) or not math.isfinite(probe[k]) for k in ("input_i", "input_tp"))
            or not -16.75 <= probe["input_i"] < -16 or probe["input_tp"] > -3):
        raise ValueError("insufficient measured dialogue margin for one 1 dB correction")
    graph = binding["filter"].replace("[outa]", ",volume=1dB:precision=double[outa]")
    return dict(binding, version=CORRECTED, post_gain_db=1, retry_probe=dict(probe), filter=graph)


def verifies_limiter(binding, samples):
    try:
        m = binding["measured"]
        expected = recipe(m["input_i"], m["input_tp"], samples, allow_limiter=True)
        if expected["version"] != LIMITED or binding.get("resampling") != "none":
            return False
        if binding.get("version") == CORRECTED:
            if type(binding.get("post_gain_db")) is not int:
                return False
            expected = correction(dict(expected, resampling="none", measured=m), samples, binding["retry_probe"])
        elif "post_gain_db" in binding or "retry_probe" in binding:
            return False
        return all(binding.get(k) == v for k, v in expected.items())
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
