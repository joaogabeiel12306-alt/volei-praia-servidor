"""
Nucleo da partida de volei de praia (sem pygame, sem rede).

Este modulo e usado pelos dois lados:
  - volei.py   -> partidas locais (1 jogador vs CPU, 2 jogadores no mesmo PC)
  - servidor.py -> partidas online (o servidor e quem manda na fisica)

Assim a partida online tem exatamente as mesmas regras e a mesma sensacao
da partida local, e ninguem consegue "roubar" mexendo no proprio cliente.
"""
import math
import random

# ---------------- Constantes ----------------
W, H = 1280, 720
GROUND = 640.0
NET_X, NET_HALF, NET_TOP = 640.0, 8.0, 420.0
BALL_R, PLAYER_R, PLAYER_CY = 22.0, 60.0, 70.0
BALL_G, PLAYER_G = 1300.0, 2600.0
PLAYER_SPEED, JUMP_V = 430.0, 1000.0
HIT_REACH, HIT_TIME = 135.0, 0.22
HIT_BUFFER = 0.12          # tolera apertar "bater" um pouco antes de poder
POINTS_TO_WIN = 15
AI_SPEED, AI_ERROR, HOME_X = 0.85, 40.0, 960.0
STEP = 1.0 / 120.0         # passo fixo da simulacao

SERVE, PLAY, POINT, OVER = range(4)


def clampf(v, a, b):
    return a if v < a else (b if v > b else v)


class Input:
    """Estado dos controles de um jogador. 'hit' e um clique (e consumido)."""
    __slots__ = ("left", "right", "jump", "hit")

    def __init__(self):
        self.left = False
        self.right = False
        self.jump = False
        self.hit = False


class Player:
    def __init__(self, side=0, x=0.0):
        self.x = x
        self.y = GROUND
        self.vx = 0.0
        self.vy = 0.0
        self.side = side
        self.dir = 1 if side == 0 else -1
        self.on_ground = True
        self.hit_done = True
        self.hit_timer = 0.0
        self.hit_cd = 0.0
        self.hit_buf = 0.0
        self.touch_cd = 0.0
        self.anim = 0.0
        self.last_move = 0.0


class Ball:
    def __init__(self):
        self.x = 640.0
        self.y = 300.0
        self.vx = 0.0
        self.vy = 0.0
        self.ang = 0.0
        self.last_side = 0
        self.touches = 0


class Match:
    """
    mode 1: jogador 2 e a CPU.   mode 2: dois humanos (local ou online).
    Chame advance(dt, in0, in1) a cada quadro; os sons saem em pop_events().
    """

    def __init__(self, mode=2, seed=None):
        self.mode = mode
        self.rng = random.Random(seed)
        self.pl = [Player(0, 320.0), Player(1, 960.0)]
        self.ball = Ball()
        self.score = [0, 0]
        self.server = 0
        self.last_scorer = 0
        self.fault_by = -1
        self.state = OVER
        self.timer = 0.0
        self.events = []
        self.ai_in = Input()
        self.ai_timer = 0.0
        self.ai_err = 0.0
        self._acc = 0.0

    # ---------- controle da partida ----------
    def start(self):
        self.score = [0, 0]
        self.server = self.rng.randint(0, 1)
        self.reset_round()

    def reset_round(self):
        self.pl = [Player(0, 320.0), Player(1, 960.0)]
        self.ball = Ball()
        self.ball.last_side = self.server
        self.ball.x = self.pl[self.server].x
        self.ball.y = 270.0
        self.fault_by = -1
        self.state = SERVE
        self.timer = 1.2

    def award_point(self, scorer):
        self.score[scorer] += 1
        self.events.append("point")
        self.last_scorer = scorer
        self.server = scorer
        self.fault_by = -1
        self.state = POINT
        self.timer = 1.5

    def pop_events(self):
        ev = self.events
        self.events = []
        return ev

    @property
    def winner(self):
        return 0 if self.score[0] > self.score[1] else 1

    # ---------- regras ----------
    def touch(self, p):
        """Conta o toque; mais de 3 toques seguidos do mesmo lado = falta."""
        b = self.ball
        if p.touch_cd > 0:
            return
        p.touch_cd = 0.25
        if b.last_side == p.side:
            b.touches += 1
        else:
            b.last_side = p.side
            b.touches = 1
        if b.touches > 3:
            self.fault_by = p.side

    def try_hit(self, p):
        b = self.ball
        cx, cy = p.x, p.y - PLAYER_CY
        dx, dy = b.x - cx, b.y - cy
        d = math.sqrt(dx * dx + dy * dy)
        if d > HIT_REACH:
            return
        if d < 0.001:
            d = 0.001
        nx, ny = dx / d, dy / d
        to_opp = 1.0 if p.side == 0 else -1.0
        vx = to_opp * 420.0 + nx * 150.0
        # segurando para frente = bola mais forte; para tras = toque suave
        hold = p.last_move * to_opp
        if hold > 0.1:
            vx *= 1.3
        elif hold < -0.1:
            vx *= 0.55
        b.vx = vx
        b.vy = -920.0 + (ny * 350.0 if ny < 0 else 0.0)
        self.touch(p)
        self.events.append("hit")
        p.hit_done = True

    # ---------- fisica ----------
    def update_player(self, i, dt, inp):
        p = self.pl[i]
        move = (1.0 if inp.right else 0.0) - (1.0 if inp.left else 0.0)
        speed = PLAYER_SPEED * (AI_SPEED if (self.mode == 1 and i == 1) else 1.0)
        p.last_move = move
        p.vx = move * speed
        if inp.jump and p.on_ground:
            p.vy = -JUMP_V
            p.on_ground = False
            self.events.append("jump")
        p.vy += PLAYER_G * dt
        p.x += p.vx * dt
        p.y += p.vy * dt
        if p.y >= GROUND:
            if not p.on_ground and p.vy > 120.0:
                self.events.append("land")
            p.y = GROUND
            p.vy = 0.0
            p.on_ground = True
        else:
            p.on_ground = False

        if p.side == 0:
            min_x, max_x = PLAYER_R, NET_X - NET_HALF - PLAYER_R
        else:
            min_x, max_x = NET_X + NET_HALF + PLAYER_R, W - PLAYER_R
        p.x = clampf(p.x, min_x, max_x)

        p.hit_cd -= dt
        p.touch_cd -= dt
        p.hit_buf -= dt
        p.anim += dt * abs(move)
        if inp.hit:
            inp.hit = False
            p.hit_buf = HIT_BUFFER
        if p.hit_buf > 0.0 and p.hit_cd <= 0.0:
            p.hit_buf = 0.0
            p.hit_timer = HIT_TIME
            p.hit_cd = 0.4
            p.hit_done = False
        if p.hit_timer > 0.0:
            p.hit_timer -= dt
            if self.state == PLAY and not p.hit_done:
                self.try_hit(p)

    def update_ball(self, dt):
        b = self.ball
        b.vy += BALL_G * dt
        b.vx *= (1.0 - 0.15 * dt)
        b.x += b.vx * dt
        b.y += b.vy * dt
        b.ang += b.vx * dt / BALL_R

        sp = math.sqrt(b.vx * b.vx + b.vy * b.vy)
        if sp > 1500.0:
            b.vx *= 1500.0 / sp
            b.vy *= 1500.0 / sp

        # paredes e teto
        if b.x < BALL_R:
            b.x = BALL_R
            b.vx = abs(b.vx) * 0.9
            self.events.append("wall")
        if b.x > W - BALL_R:
            b.x = W - BALL_R
            b.vx = -abs(b.vx) * 0.9
            self.events.append("wall")
        if b.y < BALL_R:
            b.y = BALL_R
            b.vy = abs(b.vy) * 0.9

        # rede (retangulo)
        cx = clampf(b.x, NET_X - NET_HALF, NET_X + NET_HALF)
        cy = clampf(b.y, NET_TOP, GROUND)
        dx, dy = b.x - cx, b.y - cy
        d2 = dx * dx + dy * dy
        if d2 < BALL_R * BALL_R:
            if d2 > 0.0001:
                d = math.sqrt(d2)
                nx, ny = dx / d, dy / d
                b.x = cx + nx * BALL_R
                b.y = cy + ny * BALL_R
            else:
                nx = -1.0 if b.x < NET_X else 1.0
                ny = 0.0
                b.x = NET_X + nx * (NET_HALF + BALL_R)
            vn = b.vx * nx + b.vy * ny
            if vn < 0:
                self.events.append("net")
                b.vx -= 1.6 * vn * nx
                b.vy -= 1.6 * vn * ny

        # corpo dos jogadores (quique passivo)
        for p in self.pl:
            cx, cy = p.x, p.y - PLAYER_CY
            dx, dy = b.x - cx, b.y - cy
            rr = BALL_R + PLAYER_R
            d2 = dx * dx + dy * dy
            if d2 < rr * rr and d2 > 0.0001:
                d = math.sqrt(d2)
                nx, ny = dx / d, dy / d
                b.x = cx + nx * rr
                b.y = cy + ny * rr
                vn = (b.vx - p.vx) * nx + (b.vy - p.vy) * ny
                if vn < 0:
                    b.vx -= 1.7 * vn * nx
                    b.vy -= 1.7 * vn * ny
                    self.touch(p)

        # chao = ponto
        if b.y + BALL_R >= GROUND and self.state == PLAY and self.fault_by < 0:
            b.y = GROUND - BALL_R
            self.award_point(1 if b.x < NET_X else 0)

    # ---------------- IA ----------------
    def predict_ball_x(self, y_target):
        b = self.ball
        disc = b.vy * b.vy + 2.0 * BALL_G * (y_target - b.y)
        t = (-b.vy + math.sqrt(disc)) / BALL_G if disc > 0 else 0.0
        if t < 0:
            t = 0.0
        px = b.x + b.vx * t
        min_x = BALL_R
        span = (W - BALL_R) - BALL_R
        q = (px - min_x) % (2.0 * span)
        if q > span:
            q = 2.0 * span - q
        return min_x + q

    def ai_think(self, dt):
        inp = Input()
        self.ai_in = inp
        p = self.pl[1]
        b = self.ball
        self.ai_timer -= dt
        if self.ai_timer <= 0.0:
            self.ai_timer = 0.35 + self.rng.randint(0, 99) / 200.0
            self.ai_err = self.rng.uniform(-1.0, 1.0) * AI_ERROR
        target = HOME_X
        incoming = (b.x > NET_X) or (b.vx > 80.0)
        if incoming:
            px = self.predict_ball_x(GROUND - 95.0)
            if px > NET_X:
                target = px + 30.0
        dx = target + self.ai_err - p.x
        if dx < -10.0:
            inp.left = True
        elif dx > 10.0:
            inp.right = True

        if self.state == PLAY:
            cx, cy = p.x, p.y - PLAYER_CY
            ddx, ddy = b.x - cx, b.y - cy
            d = math.sqrt(ddx * ddx + ddy * ddy)
            if d < 125.0 and p.hit_cd <= 0.0 and b.x > NET_X - 30.0:
                inp.hit = True
            if (p.on_ground and b.vy > 0 and -260.0 < ddy < -70.0
                    and abs(ddx) < 110.0 and b.x > NET_X):
                inp.jump = True
        return inp

    # ---------------- Passo de simulacao ----------------
    def step(self, dt, in0, in1):
        if self.mode == 1:
            in1 = self.ai_think(dt)
        if self.state == SERVE:
            self.timer -= dt
            self.update_player(0, dt, in0)
            self.update_player(1, dt, in1)
            b = self.ball
            b.x = self.pl[self.server].x
            b.y = 270.0
            b.vx = b.vy = 0.0
            b.last_side = self.server
            b.touches = 0
            if self.timer <= 0.0:
                self.state = PLAY
        elif self.state == PLAY:
            self.update_player(0, dt, in0)
            self.update_player(1, dt, in1)
            if self.fault_by >= 0:
                self.award_point(1 - self.fault_by)
                return
            self.update_ball(dt)
            if self.fault_by >= 0 and self.state == PLAY:
                self.award_point(1 - self.fault_by)
        elif self.state == POINT:
            self.timer -= dt
            if self.timer <= 0.0:
                win = (max(self.score) >= POINTS_TO_WIN and
                       abs(self.score[0] - self.score[1]) >= 2)
                if win:
                    self.state = OVER
                    self.events.append("win")
                else:
                    self.reset_round()

    def advance(self, dt, in0, in1):
        """Avanca a simulacao em passos fixos de 1/120 s."""
        if self.state == OVER:
            return
        self._acc += min(dt, 0.1)
        while self._acc >= STEP:
            self.step(STEP, in0, in1)
            self._acc -= STEP
            if self.state == OVER:
                self._acc = 0.0
                break

    # ---------------- Rede ----------------
    def snapshot(self):
        """Foto compacta do estado, enviada do servidor para os clientes."""
        def pl(p):
            return [round(p.x, 1), round(p.y, 1), round(p.vx, 1), round(p.vy, 1),
                    round(max(p.hit_timer, 0.0), 3), round(p.anim, 2),
                    int(p.last_move), 1 if p.on_ground else 0]
        b = self.ball
        return {
            "t": "s",
            "st": self.state,
            "sc": list(self.score),
            "sv": self.server,
            "ls": self.last_scorer,
            "p": [pl(self.pl[0]), pl(self.pl[1])],
            "b": [round(b.x, 1), round(b.y, 1), round(b.vx, 1), round(b.vy, 1),
                  round(b.ang, 2), b.last_side, b.touches],
            "ev": self.pop_events(),
        }
