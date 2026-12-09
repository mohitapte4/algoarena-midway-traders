# AlgoArena — student team Makefile
# The arena address and your token live in .env (created by make register).

-include .env
export

ARENA_URL ?= https://arena.example.edu
# The engine lives under engine/ — every target needs it importable.
# Windows Python splits PYTHONPATH on ';', everything else on ':'.
ifeq ($(OS),Windows_NT)
export PYTHONPATH := engine;.
else
export PYTHONPATH := engine:.
endif
# The season's week scenarios (the rules and event calendar of each Friday
# block) ship under season/ so the season simulator runs offline.
export SEASON_DIR := season
export SEASON_PERSIST := false

install:
	pip install -r requirements.txt

register:
	python scripts/create_team.py --remote $(ARENA_URL)

# Prove your connection end-to-end (registration code needed: CODE=...)
test-remote:
	python scripts/test_remote.py --arena $(ARENA_URL) --code $(CODE)

# Run a bot seat: make trader BOT=<id>  — TEAM_ID=<id> works too.
# Add LOG=1 to also write the bot's log to logs/<id>_<timestamp>.log.
TEAM_ID ?= $(BOT)

trader:
	TEAM_ID=$(TEAM_ID) LOG=$(LOG) python -m team.trader

# The broker always writes logs/<id>_<timestamp>.log, like the strategy seats.
broker:
	TEAM_ID=$(or $(TEAM_ID),midway_traders_broker) python -m team.broker

# Strategy seats (each writes its own log under logs/):
#   make momentum   → trader_1, moving-average crossover + event ride/fade
#   make meanrev    → trader_2, buy dips / sell the rebound + event fade
# They run a 0.1 s loop: on a scheduled event the first order decides who
# gets the cheap shares (override with TICK_INTERVAL=0.5).
SEAT_TICK ?= 0.1

momentum:
	TICK_INTERVAL=$(or $(TICK_INTERVAL),$(SEAT_TICK)) TEAM_ID=$(or $(TEAM_ID),midway_traders_trader_1) python -m team.momentum_trader

meanrev:
	TICK_INTERVAL=$(or $(TICK_INTERVAL),$(SEAT_TICK)) TEAM_ID=$(or $(TEAM_ID),midway_traders_trader_2) python -m team.mean_reversion_trader

# The Friday multi-venue layout (team/README.md, week 8). The team venues
# first, the house last; a trader runs its strategy on the first venue in its
# list. Override any of these on the command line, e.g. if the fees moved:
#   make live-momentum T1=wss://...,wss://...
HOUSE   ?= wss://feed.algoarena-st.duckdns.org
V_3SIG  ?= wss://feed-8773.algoarena-st.duckdns.org
V_STT11 ?= wss://feed-8767.algoarena-st.duckdns.org
V_GRP8  ?= wss://feed-8770.algoarena-st.duckdns.org
V_AUT3  ?= wss://feed-8769.algoarena-st.duckdns.org
T1 ?= $(V_3SIG),$(V_STT11),$(V_GRP8),$(V_AUT3)
T2 ?= $(V_STT11),$(V_3SIG),$(V_GRP8),$(V_AUT3)

live-momentum:
	$(MAKE) momentum EXCHANGE_URLS=$(T1),$(HOUSE) LINK_FEED_URL=$(HOUSE)

live-meanrev:
	$(MAKE) meanrev EXCHANGE_URLS=$(T2),$(HOUSE) LINK_FEED_URL=$(HOUSE)

live-broker:
	$(MAKE) broker EXCHANGE_URLS=$(T1)

exchange:
	python -m exchange.server

sim:
	python tests/sim_session.py

# Simulate a graded week offline against the house bots: make season WEEK=3
WEEK ?= 1
season:
	python scripts/season_sim.py --weeks $(WEEK)

# Replay a recorded block into a local dashboard: make replay FILE=sessions/<file>
replay:
	python scripts/replay_session.py $(FILE) --speed 5

# Replay a recorded block through a strategy seat, events and fills included:
#   make backtest FILE=sessions/<file> STRATEGY=momentum
STRATEGY ?= momentum
backtest:
	python scripts/event_backtest.py $(FILE) --bot $(STRATEGY)

# python -m puts the repo root on sys.path and runs the same Python as `make sim` (and CI)
test:
	python -m pytest tests/ -q

.PHONY: live-momentum live-meanrev live-broker install register trader broker momentum meanrev exchange sim season replay backtest test
