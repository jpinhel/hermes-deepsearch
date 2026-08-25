# Bibliography

Published results vs local engineering choices are kept distinct.

| Paper | arXiv | What we take from it | Local deviation |
|---|---|---|---|
| Tongyi DeepResearch Technical Report | [2510.24701](https://arxiv.org/abs/2510.24701) | Markovian workspace (question + evolving report + last observation); Heavy Mode = n explorers → synthesis from compressed reports | Explorers know each other's angles ("DO NOT cover") — our anti-convergence choice, not Tongyi's |
| SearchSwarm | [2606.09730](https://arxiv.org/abs/2606.09730) | Delegation failure modes: insufficient context, over-granulation, poor aggregation, information loss → whole-sub-goal children, running summary + visited URLs, structured digest | — |
| FS-Researcher | [2602.01566](https://arxiv.org/abs/2602.01566) | File-system workspace: bounded context cost, checkpointing | Paper is dual-agent (context builder / report writer); we use a single orchestrator |
| RhinoInsight | [2511.18743](https://arxiv.org/abs/2511.18743) | Verifiable checklist of sub-goals; evidence audit linking claims → sources | Our audit is syntactic ([n] per claim), no independent entailment check |
| Don't Stop Early | [2604.24978](https://arxiv.org/abs/2604.24978) | Evidence-aware termination; agents stop too early | Paper defines explicit per-subtask sufficiency criteria upfront; we approximate with a ≥50% redundancy signal estimated by the model — weaker |
