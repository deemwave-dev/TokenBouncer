## 🛡️ TokenBouncer Pull Request

### 📝 Summary of Changes
- Briefly describe the problem solved or feature added.

### 🎯 Motivation & Context
- Fixes issue #
- Relates to tool / agent / framework: 

### 📐 The "Lazy Senior" Rule & Architecture Checklist
Please verify the following invariants before submitting:
- [ ] **Zero-New-Dependency:** No new third-party packages were added to `pyproject.toml`.
- [ ] **Standard Library First:** Code uses built-in Python modules (`pathlib`, `json`, `csv`, `ast`, `re`, `subprocess`, `hashlib`).
- [ ] **Zero-RAM Overhead:** No persistent daemons or background processes were introduced.
- [ ] **Cross-Platform UTF-8:** File and subprocess I/O enforces `encoding="utf-8", errors="replace"`.
- [ ] **Diff Pruned:** Ran `python diff_pruner.py` to audit for over-engineering or code bloat.
- [ ] **Unit Tests Passed:** Ran `python -m unittest discover -s tests` and all existing/new tests pass.

### 🧪 Sample Output / Benchmark
```shell
# Paste sample output or before/after token reduction metric here:
```
