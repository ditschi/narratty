"""The parts of the pipeline that ``narratty.build`` puts together.

``model`` holds the plan and the options and results of a build; ``site`` decides where
the demo runs (workspace, sandbox, project environment, exit log); ``recording`` records
the silent video with VHS; ``scene_cache`` reuses footage of unchanged scenes;
``overlays`` draws browser views and overlays; ``cast`` records an asciicast and writes
its page; ``checking`` is what ``narratty check`` adds.
"""
