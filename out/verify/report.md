# AITorio verify report

- generated: 2026-12-09T21:27:22Z
- mode: full
- status: pass

## Stages
```
  [1/11] ruff              OK       42ms
  [2/11] mypy              OK      148ms
  [3/11] pytest            OK     2526ms
  [4/11] registry          OK       13ms
  [5/11] build B0          OK      292ms
  [6/11] verify B0         OK      158ms
  [7/11] inspect B0        OK      110ms
  [8/11] render B0         OK      129ms
  [9/11] serve smoke       OK      247ms
  [10/11] headless         OK     3367ms
```

## Key numbers
```
validation: status=pass errors=0 warnings=0
metrics: bbox=24x10 area=240 machines=3 belts=65 pipes=0 transport=13.733333 power=1.0
```

## Artifacts

- layout: `out/B0/layout.json`
- metrics: `out/B0/metrics.json`
- validation: `out/B0/validation.json`
- svg: `out/B0.svg`
- inspect: `out/B0/inspect.txt`
- hashes: `out/verify/hashes.txt`
