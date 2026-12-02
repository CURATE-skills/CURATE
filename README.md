# CURATE

Skills plugin that generates executable scientific workflows from natural language descriptions.

**curate-skills** is a Claude Code plugin that turns a plain-language description of a scientific
workflow into a workflow that runs on [FaaSr](https://faasr.io) or [Pegasus](https://pegasus.isi.edu)
(a CWL `workflow.yml`), stage by stage, with your approval at each gate.
It is based on the CURATE paper ([arXiv:2608.04270](https://arxiv.org/abs/2608.04270)).

```bash
git clone https://github.com/CURATE-skills/CURATE.git
```

Install, quick start, deploy and troubleshooting: [curate-skills/README.md](curate-skills/README.md).
