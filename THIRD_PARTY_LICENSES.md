# Third-party licenses

devtoli is released under the MIT License (see [LICENSE](LICENSE)).

This file lists the third-party material that is included in this repository, with the license text for each. It then lists the software that devtoli uses but does not ship.

## Bundled in this repository

### 1. three.js r170

- Files: `hub/app/static/vendor/three/three.module.js`, `hub/app/static/vendor/three/OrbitControls.js`
- Used for: the 3D office view in the dashboard
- Source: https://github.com/mrdoob/three.js
- License: MIT. The same text ships next to the files in `hub/app/static/vendor/three/LICENSE`.

```text
The MIT License

Copyright © 2010-2024 three.js authors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

### 2. OpenSpec generated files

- Files: everything under `.claude/skills/openspec-*/` and `.claude/commands/opsx/`
- What they are: generated output of the `@fission-ai/openspec` CLI (the files record generator version 1.14.3). They are not written by this project and are kept as generated.
- Source: https://github.com/Fission-AI/OpenSpec
- License: MIT

```text
MIT License

Copyright (c) 2025 FISSION AI INC

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### 3. Example workflows derived from claude-code-action

- Files: `claude.yml` and `claude-review.yml`, in both `.github/workflows/` and `templates/repo/.github/workflows/`
- What they are: workflows derived from the usage examples of `anthropics/claude-code-action`. The action itself is not bundled. The workflows reference it with `uses:` and GitHub fetches it at run time.
- Source: https://github.com/anthropics/claude-code-action
- License: MIT

```text
MIT License

Copyright (c) 2025 Anthropic, PBC

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Not bundled, installed or invoked by the user

None of the following is distributed with devtoli. You install it yourself, or devtoli calls it as a separate program. Each item is used under its own license and terms.

### Python dependencies

Installed with `pip` from `hub/requirements.txt` and `hub/requirements-dev.txt`. Their own dependencies are not listed here.

| Package | License | Needed for |
|---|---|---|
| fastapi | MIT | running |
| uvicorn | BSD-3-Clause | running |
| httpx | BSD-3-Clause | running |
| pydantic | MIT | running |
| pytest | MIT | development |
| pytest-asyncio | Apache-2.0 | development |
| pytest-timeout | MIT | development |
| ruff | MIT | development |

### Programs and services

| Component | License | How devtoli uses it |
|---|---|---|
| Claude Code CLI | Proprietary, under Anthropic's terms | Runs the agents. Installed and logged in by you. Never redistribute an image that contains it, for example one built from `hub/Dockerfile`. |
| GitHub CLI (`gh`) | MIT | Clones, labels, secrets and pull requests. |
| git | GPL-2.0 | Invoked as a separate program for clones, worktrees and diffs. |
| OpenSpec CLI (`@fission-ai/openspec`) | MIT | `openspec init` during onboarding, when the CLI is available. |
| whisper.cpp | MIT | Optional local speech-to-text. |
| Whisper model weights | MIT | Downloaded by `scripts/setup-voice.sh`, not stored in this repository. |
| ffmpeg | LGPL or GPL, depending on the build | Converts recorded audio for whisper.cpp. Invoked as a separate program. |
| OpenHands SDK | MIT | Optional second engine, installed in its own virtual environment. |
| Arize Phoenix | Elastic License 2.0 | Optional tracing. Runs as a separate container and is not part of devtoli. |
| macOS `say` | Part of macOS, under Apple's terms | Optional text-to-speech on macOS. |
