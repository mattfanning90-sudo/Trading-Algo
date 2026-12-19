#!/bin/sh
exec python -m trading_algo.dashboard --site --account full --public --host 0.0.0.0 --port "${PORT:?PORT not set}"
