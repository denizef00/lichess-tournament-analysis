Model Report — Lichess Hourly Bullet
1. The problem card
Row	Answer
Unit	One game from an Hourly Bullet arena tournament.
Target	White's score (win = 1, draw = 0.5, loss = 0) minus White's Elo expected score, 1 / (1 + 10^((black_elo − white_elo) / 400)). Only games with both pre-game ratings, a decisive or drawn result, and at least 10 plies, played before 2026-12-16 00:00 UTC (analysis games only, as defined in the serving layer).
Prediction time and horizon	Right after ply 10 (5 moves by each side), looking ahead to the end of the same game.
Known at that time	Known: both pre-game ratings, colours, berserk flags, the first 10 plies and the opening matched from those plies only. Not known: result, termination, post-game rating changes, total number of moves, later moves, clock use after ply 10.
Decision it serves	A bullet player or coach deciding which openings to keep in a repertoire for their rating band.
Cost of errors	Treated as symmetric: overrating an opening and underrating it both lead to a worse repertoire choice, and we have no evidence that one costs more.
Baselines to beat	(1) Elo expectation alone (predicted residual = 0). (2) Mean residual of the training games (captures White's first-move advantage).

Data size: 573,002 rows (games) from 652 tournaments, on 21 local days with games between 2026-10-08 and 2026-12-15. The target is not rare.