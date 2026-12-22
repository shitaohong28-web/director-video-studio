# Third-party inventory and release limits

No binary, model, font, media, cookie or private runtime is bundled. Optional
installed dependencies remain the user's responsibility to obtain and configure.
This inventory does not claim a complete redistribution clearance.

| Component | Evidence and current disposition |
|---|---|
| Python | Standard library used for metadata/configuration. Interpreter not bundled. |
| Orkas VideoStudio | Installed package declares MIT. Modified local CLI is not bundled; exact upstream attribution and changes require release review. |
| FFmpeg/ffprobe | Not bundled. License depends on build flags, included codecs and libraries. Check the selected binary and source obligations before redistribution. |
| Whisper and models | Not bundled. Code license does not establish the selected model's license. |
| NumPy 2.2.6 | Installed metadata includes BSD notices and bundled-library terms. Not bundled in this candidate. |
| OpenCV headless 4.12.0.88 | Installed metadata and license files require checking transitive binary notices. Not bundled. |
| webrtcvad wheels 2.0.14.post1 | Installed distribution includes license metadata; not bundled. |
| Pillow, psutil and other optional Python tools | Resolve exact versions, license notices and dependency closure before a distributable runtime is prepared. |
| Fonts, reference films and user media | Excluded. No publication rights inferred from local possession or historical use. |
| Provider APIs | No service code/model weights bundled. Provider terms and per-job consent remain separate. |

The repository contains project source and documentation for public viewing.
No separate open-source license is included. Third-party components and their
terms remain separate from this source export.
