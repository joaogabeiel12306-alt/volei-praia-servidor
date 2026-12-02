"""
Nucleo da partida de volei de praia (sem pygame, sem rede).

Este modulo e usado pelos dois lados:
  - volei.py   -> partidas locais (1 jogador vs CPU, 2 jogadores no mesmo PC)
  - servidor.py -> partidas online (o servidor e quem manda na fisica)

Assim a partida online tem exatamente as mesmas regras e a mesma sensacao
da partida local, e ninguem consegue "roubar" mexendo no proprio cliente.

Novidades da v7
  - CORTADA: no ar, com a bola acima do tronco, o golpe vai para baixo.
  - MIRA: segurar para frente = forte, para tras = suave, BAIXO = largada.
  - So se bate na bola do SEU lado da rede.
  - Saque de verdade (bola sobe quando o sacador bate), com area de saque.
  - v17: quique no corpo CONTA como toque (3 por lado, o 4o e falta).
  - O rally acelera depois de muitos toques (acaba o rally eterno).
  - IA com 3 dificuldades; pontos para vencer configuravel.
"""
import math
import random

# ---------------- Constantes ----------------
W, H = 1280, 720
GROUND = 640.0
NET_X, NET_HALF, NET_TOP = 640.0, 8.0, 420.0
NET_BOT = NET_TOP + 100.0       # a rede tem 1 m de altura (v18): nao vai ate o chao; por baixo e falta
BALL_R, PLAYER_R, PLAYER_CY = 22.0, 60.0, 70.0
BALL_G, PLAYER_G = 1300.0, 2600.0
PLAYER_SPEED, JUMP_V = 430.0, 1000.0
HIT_REACH, HIT_TIME = 135.0, 0.22
HIT_RX, HIT_UP, HIT_DN = 100.0, 140.0, 78.0   # alcance REAL: braco na frente / acima da cabeca / ao nivel dos pes
HIT_BUFFER = 0.12          # tolera apertar "bater" um pouco antes de poder
POINTS_TO_WIN = 15
POINTS_OPTIONS = (7, 11, 15, 21)
HOME_X = 960.0
STEP = 1.0 / 120.0         # passo fixo da simulacao

SERVE_READY = 0.5          # tempo ate o saque liberar
SERVE_AUTO = 6.0           # saque automatico se ninguem bater
SERVE_ZONE = 220.0         # o sacador fica pelo menos isto longe da rede
SERVE_VY = -780.0
RALLY_BOOST_FROM = 2       # a partir deste toque a bola acelera
RALLY_BOOST_STEP = 0.30
RALLY_BOOST_MAX = 2.40

SERVE, PLAY, POINT, OVER = range(4)

# Dificuldades da CPU
LINE_MARGIN = 55.0          # linhas da quadra (igual ao desenho 3D): bola caindo fora = ponto do adversario
GROUND_REACH_BONUS = 75.0     # alcance extra dos bracos no chao
POINT_CAP = 4               # teto do placar: ao chegar em (pontos + 4) vence mesmo sem 2 de diferenca

LEVELS = (
    dict(name="FÁCIL", speed=0.50, err=160.0, think=(0.70, 1.30), jump=True, power=False, combo=0.0, tip=0.0),
    dict(name="MÉDIO", speed=0.85, err=40.0, think=(0.35, 0.85), jump=True, power=False, combo=0.30, tip=0.0),
    dict(name="DIFÍCIL", speed=1.0, err=34.0, think=(0.18, 0.44), jump=True, power=True, combo=0.80, tip=0.20),
)


def clampf(v, a, b):
    return a if v < a else (b if v > b else v)


def spike_angle(x0, y0, speed, a_target):
    """Maior angulo (para baixo) <= a_target com o qual a bola ainda passa por
    cima da rede. Se nem na horizontal passar, bate um pouco para cima."""
    dn = abs(NET_X - x0)
    limit = NET_TOP - BALL_R - 16.0
    a = a_target
    while a > -0.55:
        c = math.cos(a)
        t = dn / (speed * c * 0.95) if dn > 1.0 else 0.0
        y = y0 + speed * math.sin(a) * t + 0.5 * BALL_G * t * t
        if y <= limit:
            return a
        a -= 0.03
    return -0.55


def reach_norm(p, b):
    """Distancia normalizada da bola ate a area que o jogador realmente alcanca (<= 1 = alcanca).
    Elipse do tamanho do corpo + bracos (100 px pro lado, 140 pra cima, 78 pra baixo do centro)."""
    dx = b.x - p.x
    dy = b.y - (p.y - PLAYER_CY)
    ry = HIT_UP if dy < 0.0 else HIT_DN
    if not p.on_ground:
        ry = HIT_UP * 0.92 if dy < 0.0 else HIT_DN
    return math.hypot(dx / HIT_RX, dy / ry)


def launch(x0, y0, xt, T, drag=0.15):
    """Velocidade (vx, vy) para a bola sair de (x0, y0) e cair no chao em x = xt apos T segundos.
    Se nao passar por cima da rede, aumenta o tempo de voo (arco maior) ate passar."""
    yt = GROUND - BALL_R
    limit = NET_TOP - BALL_R - 10.0
    for _ in range(18):
        vx = (xt - x0) * drag / (1.0 - math.exp(-drag * T))
        vy = (yt - y0 - 0.5 * BALL_G * T * T) / T
        k = (NET_X - x0) * drag / vx if abs(vx) > 1e-6 else 2.0
        if (NET_X - x0) * (xt - NET_X) < 0.0 or k >= 0.999 or k <= 0.0:
            break
        tn = -math.log(1.0 - k) / drag
        if y0 + vy * tn + 0.5 * BALL_G * tn * tn <= limit:
            break
        T *= 1.08
    return vx, vy


class Input:
    """Estado dos controles de um jogador. 'hit' (ataque LEVE: pingo / manchete) e 'strong'
    (ataque FORTE: corte / batida) sao cliques (consumidos)."""
    __slots__ = ("left", "right", "jump", "down", "hit", "strong")

    def __init__(self):
        self.left = False
        self.right = False
        self.jump = False
        self.down = False
        self.hit = False
        self.strong = False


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
        self.last_down = False
        self.hit_kind = "attack"
        self.contact_t = 0.0      # ha quanto tempo a bola esta encostada no corpo (v17)
        self.hit_strong = False   # o golpe atual e FORTE (v20)? senao e LEVE
        self.pending_strong = False


class Ball:
    def __init__(self):
        self.x = 640.0
        self.y = 300.0
        self.vx = 0.0
        self.vy = 0.0
        self.ang = 0.0
        self.last_side = 0
        self.touches = 0
        self.wob_t = 0.0        # desvio em pleno voo depois do corte forte (tempo ate acontecer)
        self.wob_fx = 1.0
        self.wob_dvy = 0.0


class AIState:
    __slots__ = ("timer", "err", "wait", "hold", "combo", "tip")

    def __init__(self):
        self.timer = 0.0
        self.err = 0.0
        self.wait = -1.0
        self.hold = 0
        self.combo = False
        self.tip = False


def x_limits(side, serving=False):
    """Limites de x de um jogador. 'serving' = ele e o sacador na fase de saque."""
    if side == 0:
        lo, hi = PLAYER_R, NET_X - NET_HALF - PLAYER_R
        if serving:
            hi = NET_X - SERVE_ZONE
    else:
        lo, hi = NET_X + NET_HALF + PLAYER_R, W - PLAYER_R
        if serving:
            lo = NET_X + SERVE_ZONE
    return lo, hi


def move_player(p, dt, left, right, jump, speed=PLAYER_SPEED, serving=False):
    """Movimento do corpo do jogador (sem bater na bola). Devolve lista de eventos.

    E usada pelo Match e tambem pelo cliente online para PREVER o proprio
    movimento sem esperar o ping.
    """
    ev = []
    move = (1.0 if right else 0.0) - (1.0 if left else 0.0)
    p.last_move = move
    p.vx = move * speed
    if jump and p.on_ground:
        p.vy = -JUMP_V
        p.on_ground = False
        ev.append("jump")
    p.vy += PLAYER_G * dt
    p.x += p.vx * dt
    p.y += p.vy * dt
    if p.y >= GROUND:
        if not p.on_ground and p.vy > 120.0:
            ev.append("land")
        p.y = GROUND
        p.vy = 0.0
        p.on_ground = True
    else:
        p.on_ground = False
    lo, hi = x_limits(p.side, serving)
    p.x = clampf(p.x, lo, hi)
    p.anim += dt * abs(move)
    return ev


class Match:
    """
    mode 1: jogador 2 e a CPU.   mode 2: dois humanos (local ou online).
    mode 3: duas CPUs (so para testes).
    Chame advance(dt, in0, in1) a cada quadro; os sons saem em pop_events()
    e os efeitos visuais (poeira, impacto) em pop_fx().
    """

    def __init__(self, mode=2, seed=None, points=POINTS_TO_WIN, level=1, level0=None):
        self.mode = mode
        self.rng = random.Random(seed)
        self.points = points if points in POINTS_OPTIONS else POINTS_TO_WIN
        self.levels = [LEVELS[level0 if level0 is not None else level], LEVELS[level]]
        self.pl = [Player(0, 320.0), Player(1, 960.0)]
        self.ball = Ball()
        self.score = [0, 0]
        self.server = 0
        self.last_scorer = 0
        self.fault_by = -1
        self.state = OVER
        self.timer = 0.0
        self.serve_clock = SERVE_AUTO
        self.rally = 0
        self.events = []
        self.fx = []
        self.ai = [AIState(), AIState()]
        self.ai_in = Input()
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
        self.timer = SERVE_READY
        self.serve_clock = SERVE_AUTO
        self.rally = 0
        for a in self.ai:
            a.wait = -1.0

    def award_point(self, scorer):
        self.ball.wob_t = 0.0                   # sem desvio pendente depois do ponto
        self.score[scorer] += 1
        self.events.append("point")
        self.fx.append(("p", self.ball.x, self.ball.y))
        self.last_scorer = scorer
        self.server = scorer
        self.fault_by = -1
        self.state = POINT
        self.timer = 0.9

    def pop_events(self):
        ev = self.events
        self.events = []
        return ev

    def pop_fx(self):
        fx = self.fx
        self.fx = []
        return fx

    @property
    def winner(self):
        return 0 if self.score[0] > self.score[1] else 1

    def is_ai(self, i):
        return self.mode == 3 or (self.mode == 1 and i == 1)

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
        self.rally += 1
        if b.touches > 3:
            self.fault_by = p.side

    def rally_boost(self):
        extra = max(0, self.rally - RALLY_BOOST_FROM)
        return 1.0 + min(RALLY_BOOST_MAX, RALLY_BOOST_STEP * extra)

    def serve(self, p, auto=False):
        """Saque: a bola sobe e vai para o outro lado. Segurar frente = forte,
        tras = suave, BAIXO = saque curto."""
        b = self.ball
        b.wob_t = 0.0
        to_opp = 1.0 if p.side == 0 else -1.0
        hold = 0.0 if auto else p.last_move * to_opp
        if p.last_down and not auto:
            vx, vy = to_opp * 300.0, -700.0                      # saque curto (segurando BAIXO)
        elif p.hit_strong and not auto:
            vx, vy = to_opp * (540.0 + 120.0 * hold), SERVE_VY   # saque FORTE
        else:
            vx, vy = to_opp * (400.0 + 130.0 * hold), SERVE_VY
        b.vx, b.vy = vx, vy
        b.last_side = p.side
        b.touches = 1
        self.rally = 1
        p.hit_done = True
        p.touch_cd = 0.25
        self.state = PLAY
        self.events.append("hit")
        self.fx.append(("h", b.x, b.y))

    def try_hit(self, p):
        b = self.ball
        # so se bate na bola do SEU lado da rede
        if (p.side == 0 and b.x > NET_X) or (p.side == 1 and b.x < NET_X):
            return
        cx, cy = p.x, p.y - PLAYER_CY
        dx, dy = b.x - cx, b.y - cy
        d = math.sqrt(dx * dx + dy * dy)
        if reach_norm(p, b) > 1.0:
            return                                   # fora do alcance real (corpo + bracos)
        reach_limit = HIT_UP
        if d < 0.001:
            d = 0.001
        nx, ny = dx / d, dy / d
        to_opp = 1.0 if p.side == 0 else -1.0
        hold = p.last_move * to_opp          # +1 frente, -1 tras
        boost = self.rally_boost()
        airborne = not p.on_ground
        above = dy < -10.0 and dx * to_opp > -25.0
        a_hi = clampf(0.30 + (-dy) / reach_limit * 0.45, 0.30, 0.78)
        kind = "attack"
        done = False
        b.wob_t = 0.0
        light = not p.hit_strong                      # ATAQUE LEVE (bolinha) x FORTE (quadrado)
        if light and airborne and above:
            # PINGO (largada): toque leve, cai logo depois da rede. De longe vira um arco curto.
            jit0 = self.rng.uniform(-10.0, 10.0)
            b.vx, b.vy = launch(b.x, b.y, NET_X + to_opp * (105.0 + 45.0 * max(0.0, hold) + jit0), 0.62)
            kind = "tip"
            done = True
        elif light:
            # Levantamento/manchete: perde velocidade horizontal e sobe em arco alto.
            b.vx = to_opp * (55.0 + 35.0 * hold)
            b.vy = -760.0
            kind = "set"
            done = True
        elif above:
            # CORTE FORTE (v12): alvo + tempo de voo. Quanto mais alto e mais PERTO DA REDE,
            # mais rapido e ingreme; de longe o tempo curto nao passa a rede e vira arco.
            # O destino NAO e fixo: depende de onde a bola esta em relacao ao corpo, da altura,
            # da direcao segurada, de uma pitada de sorte e do adversario. Pode cair curto,
            # no meio, no fundo ou BATER NA PAREDE do fundo e voltar (como na v11).
            opp = self.pl[1 - p.side]
            ahead = clampf((dx * to_opp) / 90.0, -1.0, 1.0)             # bola na frente (+) ou atras (-)
            height_factor = clampf((-dy - 5.0) / 105.0, 0.0, 1.0)
            away_pull = 0.30 * ((500.0 if abs(opp.x - NET_X) < 330.0 else 160.0) - 330.0)
            depth = (340.0 + 150.0 * ahead + 130.0 * hold + 80.0 * (height_factor - 0.4)
                     + away_pull + self.rng.gauss(0.0, 150.0))
            roll = self.rng.random()
            if roll < 0.13:
                depth = self.rng.uniform(105.0, 190.0)                   # largadinha curta de ataque
            elif roll < 0.30:
                depth = self.rng.uniform(640.0, 1000.0)                  # tiro de parede: bate no fundo e volta
            depth = clampf(depth, 105.0, 1000.0)
            T = (0.80 - 0.16 * height_factor - 0.10 * (1.0 if airborne else 0.0) - 0.08 * hold) / boost
            T *= self.rng.uniform(0.85, 1.35) * (0.85 + 0.30 * min(depth, 700.0) / 700.0)
            b.vx, b.vy = launch(b.x, b.y, NET_X + to_opp * depth, max(0.30, T))
            b.wob_t = self.rng.uniform(0.20, 0.42)          # DESVIO: a trajetoria muda um pouco depois do corte
            b.wob_fx = self.rng.uniform(0.86, 1.14)
            b.wob_dvy = self.rng.uniform(-70.0, 150.0)
            kind = "attack"
            done = True
        if not done:
            vx = to_opp * 420.0 + nx * 150.0
            if hold > 0.1:
                vx *= 1.3
            elif hold < -0.1:
                vx *= 0.55
            b.vx = vx * boost
            b.vy = -920.0 + (ny * 350.0 if ny < 0 else 0.0)
        p.hit_kind = kind
        self.touch(p)
        self.events.append("hit")
        self.fx.append((kind, b.x, b.y))
        p.hit_done = True

    # ---------- fisica ----------
    def update_player(self, i, dt, inp):
        p = self.pl[i]
        speed = PLAYER_SPEED * (self.levels[i]["speed"] if self.is_ai(i) else 1.0)
        if self.is_ai(i) and self.rally > 5:
            speed *= max(0.45, 1.0 - 0.05 * (self.rally - 5))      # cansaco: rally eterno nao existe
        serving = (self.state == SERVE and i == self.server)
        ev = move_player(p, dt, inp.left, inp.right, inp.jump, speed, serving)
        p.last_down = bool(inp.down)
        for e in ev:
            self.events.append(e)
            self.fx.append(("d", p.x, GROUND))

        p.hit_cd -= dt
        p.touch_cd -= dt
        p.hit_buf -= dt
        if inp.hit or inp.strong:
            p.pending_strong = bool(inp.strong)          # se apertou os dois, vale o FORTE
            inp.hit = False
            inp.strong = False
            p.hit_buf = HIT_BUFFER
        if p.hit_buf > 0.0 and p.hit_cd <= 0.0:
            p.hit_strong = p.pending_strong
            p.hit_buf = 0.0
            p.hit_timer = HIT_TIME
            p.hit_cd = 0.4
            p.hit_done = False
        if p.hit_timer > 0.0:
            p.hit_timer -= dt
            if not p.hit_done:
                if self.state == PLAY:
                    self.try_hit(p)
                elif self.state == SERVE and i == self.server and self.timer <= 0.0:
                    self.serve(p)

    def update_ball(self, dt):
        b = self.ball
        if b.wob_t > 0.0:
            b.wob_t -= dt
            if b.wob_t <= 0.0:                       # a bola da uma guinada/queda no meio do voo
                b.vx *= b.wob_fx
                b.vy += b.wob_dvy
                self.fx.append(("w", b.x, b.y))
        old_x = b.x
        b.vy += BALL_G * dt
        b.vx *= (1.0 - 0.15 * dt)
        b.x += b.vx * dt
        b.y += b.vy * dt
        b.ang += b.vx * dt / BALL_R

        sp = math.sqrt(b.vx * b.vx + b.vy * b.vy)
        if sp > 2600.0:
            b.vx *= 2600.0 / sp
            b.vy *= 2600.0 / sp

        # paredes e teto
        if b.x < BALL_R:
            b.x = BALL_R
            b.vx = abs(b.vx) * 0.9
            self.events.append("wall")
        if b.x > W - BALL_R:
            b.x = W - BALL_R
            b.vx = -abs(b.vx) * 0.9
            self.events.append("wall")
        # Sem colisão superior: a bola pode subir livremente, inclusive fora da tela.
        # A câmera indica sua posição quando ela ultrapassa o enquadramento.

        # rede (retangulo)
        cx = clampf(b.x, NET_X - NET_HALF, NET_X + NET_HALF)
        cy = clampf(b.y, NET_TOP, NET_BOT)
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
                self.fx.append(("n", b.x, b.y))
                b.vx -= 1.6 * vn * nx
                b.vy -= 1.6 * vn * ny

        # v18: a bola cruzou o plano da rede POR BAIXO da rede = falta de quem tocou por ultimo
        if (self.state == PLAY and self.fault_by < 0 and (old_x - NET_X) * (b.x - NET_X) < 0.0
                and b.y >= NET_BOT + BALL_R * 0.5):
            self.events.append("out")
            self.fx.append(("o", b.x, b.y))
            self.award_point(1 - b.last_side)
            return

        # corpo dos jogadores (v17): QUALQUER contato do corpo com a bola e toque.
        # - contato novo (a bola chegou e bateu) conta;
        # - contato continuo (bola "equilibrada" na cabeca) conta de novo a cada 0,30 s.
        # Assim nao existe embaixadinha nem equilibrio infinito: 3 toques por lado, o 4o e falta.
        for p in self.pl:
            cx, cy = p.x, p.y - PLAYER_CY
            dx, dy = b.x - cx, b.y - cy
            rr = BALL_R + PLAYER_R
            d2 = dx * dx + dy * dy
            if d2 < (rr + 1.5) * (rr + 1.5) and d2 > 0.0001:
                d = math.sqrt(d2)
                nx, ny = dx / d, dy / d
                if d < rr:
                    b.x = cx + nx * rr
                    b.y = cy + ny * rr
                    vn = (b.vx - p.vx) * nx + (b.vy - p.vy) * ny
                    if vn < 0:
                        b.vx -= 1.7 * vn * nx
                        b.vy -= 1.7 * vn * ny
                fresh = p.contact_t <= 0.0
                p.contact_t += dt
                if self.state == PLAY and self.fault_by < 0 and p.touch_cd <= 0.0 and (fresh or p.contact_t >= 0.30):
                    p.contact_t = 0.0001
                    self.touch(p)
                    b.wob_t = 0.0
                    self.events.append("bump")
                    self.fx.append(("b", b.x, b.y))
            else:
                p.contact_t = 0.0

        # chao = ponto
        if b.y + BALL_R >= GROUND and self.state == PLAY and self.fault_by < 0:
            b.y = GROUND - BALL_R
            if b.x < LINE_MARGIN or b.x > W - LINE_MARGIN:
                # BOLA FORA: o ponto e do adversario de quem tocou por ultimo
                self.events.append("out")
                self.fx.append(("o", b.x, b.y))
                self.award_point(1 - b.last_side)
            else:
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

    def ai_think(self, dt, side=1):
        """Controles da CPU do lado 'side' (0 ou 1), conforme a dificuldade dela."""
        inp = Input()
        lv = self.levels[side]
        st = self.ai[side]
        p = self.pl[side]
        b = self.ball
        to_opp = 1.0 if side == 0 else -1.0
        home = HOME_X if side == 1 else W - HOME_X
        own_side = (lambda x: x < NET_X) if side == 0 else (lambda x: x > NET_X)

        st.timer -= dt
        if st.timer <= 0.0:
            lo, hi = lv["think"]
            st.timer = self.rng.uniform(lo, hi)
            st.err = self.rng.uniform(-1.0, 1.0) * lv["err"] * (1.0 + 1.3 * (self.rally_boost() - 1.0))
            st.hold = 1 if (lv["power"] or self.rng.random() < 0.4) else 0
            st.combo = self.rng.random() < lv["combo"]
            st.tip = self.rng.random() < lv["tip"]

        if self.state == SERVE:
            if side == self.server:
                if st.wait < 0.0:
                    st.wait = self.rng.uniform(0.15, 0.7)
                if self.timer <= 0.0:
                    st.wait -= dt
                    if st.wait <= 0.0:
                        if st.hold > 0 and lv["power"]:
                            inp.strong = True                # saque FORTE
                        else:
                            inp.hit = True                   # saque leve
                        if st.hold > 0 and lv["power"]:
                            if to_opp > 0:
                                inp.right = True
                            else:
                                inp.left = True
            return inp

        target = home
        incoming = own_side(b.x) or (b.vx * to_opp < -80.0)
        if incoming:
            px = self.predict_ball_x(GROUND - 95.0)
            if own_side(px):
                target = px - to_opp * 30.0
        dx = target + st.err - p.x
        if dx < -10.0:
            inp.left = True
        elif dx > 10.0:
            inp.right = True

        if self.state == PLAY:
            cx, cy = p.x, p.y - PLAYER_CY
            ddx, ddy = b.x - cx, b.y - cy
            d = math.sqrt(ddx * ddx + ddy * ddy)
            near_net_side = (b.x - NET_X) * to_opp < 0.0
            if reach_norm(p, b) < 0.95 and p.hit_cd <= 0.0 and near_net_side:
                inp.strong = True                       # por padrao: golpe FORTE
                first_touch = not (b.last_side == side and b.touches >= 1)
                if p.on_ground:
                    if st.combo and first_touch:
                        inp.strong, inp.hit = False, True   # levantada LEVE, para atacar depois
                else:
                    if ddy < -10.0:
                        if st.tip:
                            inp.strong, inp.hit = False, True   # pingo (ataque leve)
                        elif lv["power"]:
                            inp.left, inp.right = (to_opp < 0), (to_opp > 0)   # cortada forte
            if (lv["jump"] and p.on_ground and b.vy > 0 and -260.0 < ddy < -70.0
                    and abs(ddx) < 110.0 and near_net_side):
                inp.jump = True
        return inp

    # ---------------- Passo de simulacao ----------------
    def step(self, dt, in0, in1):
        if self.mode == 1:
            in1 = self.ai_think(dt, 1)
        elif self.mode == 3:
            in0 = self.ai_think(dt, 0)
            in1 = self.ai_think(dt, 1)
        if self.state == SERVE:
            self.timer -= dt
            if self.timer <= 0.0:
                self.serve_clock -= dt
            self.update_player(0, dt, in0)
            self.update_player(1, dt, in1)
            if self.state == SERVE:
                b = self.ball
                sp = self.pl[self.server]
                b.x = sp.x
                b.y = 270.0
                b.vx = b.vy = 0.0
                b.last_side = self.server
                b.touches = 0
                if self.serve_clock <= 0.0:
                    self.serve(sp, auto=True)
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
                win = ((max(self.score) >= self.points and
                        abs(self.score[0] - self.score[1]) >= 2) or
                       max(self.score) >= self.points + POINT_CAP)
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
                    int(p.last_move), 1 if p.on_ground else 0, getattr(p, "hit_kind", "attack")]
        b = self.ball
        snap = {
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
        fx = self.pop_fx()
        if fx:
            snap["fx"] = [[k, int(x), int(y)] for k, x, y in fx]
        if self.state == SERVE:
            snap["rd"] = 1 if self.timer <= 0.0 else 0     # saque liberado?
        return snap
