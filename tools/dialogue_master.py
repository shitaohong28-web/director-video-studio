"""A bounded, sample-preserving fallback for high-crest-factor dialogue."""
import math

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


def verifies_limiter(binding, samples):
    try:
        m = binding["measured"]
        expected = recipe(m["input_i"], m["input_tp"], samples, allow_limiter=True)
        return (expected["version"] == LIMITED and binding.get("resampling") == "none"
                and all(binding.get(k) == v for k, v in expected.items()))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
