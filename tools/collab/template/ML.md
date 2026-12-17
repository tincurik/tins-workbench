# Optional: ML projects (competitions, modelling)

Nothing here is needed for other kinds of project. Read it only if this project trains models.

- **Fix the CV split once.** One agent writes the fold assignment to a file and shares it through the private data store. Everyone
  hashes it: `python3 collab.py cvhash folds.csv` prints a 12-character hash. Put it in every experiment's setup:
  `claim "lgbm v3" --set data=v3 --set cv=<hash> --set model=lgbm --set params=<short string or a hash of at most 16 characters>`. Scores measured on different
  folds do not compare, and the hash shows when that happens.
- **Identity of an experiment** = data version + CV hash + model + params (+ seed if it matters). Put anything that changes the number
  into `--set`; leave out what does not (machine, run time).
- **Out-of-fold and test predictions** are too big for git. Share them in a private dataset store both sides can read (a private Hugging
  Face dataset, a Kaggle private dataset, a shared bucket) and give the location in the result: `--data oof=<link> --data cv=<hash>`.
  Blending then needs only the links.
- **Score** goes in `--score` as the CV number; put the public leaderboard number in `--data lb=...` when known.
