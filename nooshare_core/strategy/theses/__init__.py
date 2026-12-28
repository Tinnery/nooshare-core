"""Strategy theses — the algorithm extension point.

Layout, one responsibility per module:

  * ``thesis.py``   the identity base (NAME / PLUGIN_ID / PLUGIN_VERSION), the
                    parameter protocol, and the score quantization every Signal
                    needs to survive the dataset round trip;
  * ``context.py``  the research-side view handed to a thesis: Backtest's market
                    decision context plus the decision-day feature slice;
  * ``catalog.py``  the static PLUGIN_ID -> implementation index the CLI and the
                    GenerateSignalRun Task resolve through;
  * one package per thesis, holding its parameters and its rule.

Nothing here is auto-discovered and nothing here registers itself: the catalog is
a literal, so ``--thesis <id>`` resolves deterministically or fails at parse time.
"""
