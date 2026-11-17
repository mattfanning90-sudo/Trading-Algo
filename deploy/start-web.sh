#!/bin/sh
exec python -m trading_algo.dashboard --account full --public --host 0.0.0.0 --port "${PORT:?PORT not set}"
