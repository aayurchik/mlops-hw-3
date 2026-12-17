from nimbus.config import load_config

for version in ["baseline", "candidate"]:
    cfg = load_config(version)
    assert cfg.version == version
    assert cfg.model.embedding.dimension == 1024
    assert len(cfg.evaluation.case_ids) == 12
    print(cfg.version, cfg.model.llm.name, cfg.model.embedding.name, cfg.retrieval.strategy)