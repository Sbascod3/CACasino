# Casino Dorado

Casino local con fichas ficticias, cinco juegos y una interfaz única en un solo archivo.
Está pensado para entretenimiento: no se maneja dinero real.

## Ejecutar

```bash
python casino.py [puerto]
```

Por defecto escucha en `http://127.0.0.1:8000`. Solo necesita Python 3 y su
biblioteca estándar; no hay dependencias externas ni paso de build.

El estado (saldo, historial y jornada deportiva) se guarda en
`casino_state.json` para sobrevivir a un reinicio del servidor. Para empezar
de cero, borra ese archivo o envía `POST /api/reset` al servidor.

## Render

Para desplegar en Render, usa el `render.yaml` incluido (o crea una Web Service
con build `pip install -r requirements.txt` y start `python casino.py`). La app
lee la variable `PORT` y escucha en `0.0.0.0`, así que funciona con el puerto
que asigne Render. El estado se guarda en `casino_state.json`; en Render es
efímero, así que se reinicia al redeployar.

## Juegos y RTP

| Juego | Cómo funciona | RTP |
|---|---|---|
| Tragamonedas | Tres ruedas y cinco símbolos. Tres iguales pagan 3x a 26x; dos iguales devuelven la apuesta. | 91,2% |
| Ruleta americana | 0 y 00, 38 casillas. Número pleno 36x; colores, paridad y rangos 2x. | 94,74% |
| Dados | Un d100. Elige “mayor que” o “menor que” y ajusta la zona; paga 95 / probabilidad. | 95,0% |
| Blackjack | 6:5, la banca se planta en 17, sin dividir y doble solo con 9/10/11. Aproximado con estrategia básica. | ≈97,8% |
| Deportes | Seis partidos, elección 1/X/2 y cuotas con 10% de margen de la casa. | ≈90,9% |

La casa tiene ventaja en todos los juegos por diseño. Los RTP son teóricos por
apuesta; el blackjack depende de la jugada.

## Estructura

- `casino.py`: servidor HTTP, lógica de juegos, probabilidades, apuestas e historial.
- `index.html`: interfaz (HTML, CSS y JS en un solo archivo, sin compilación).
- `casino_state.json`: estado persistente.
- Copias anteriores locales (`*.bak`): no se versionan.

## Notas

- Las tiradas usan `random.SystemRandom`, así que no son predecibles desde el código.
- El saldo y el historial se guardan en el equipo; no se envían a ningún servidor.
- Recarga 1.000 fichas desde la interfaz cuando necesites.
- Juega con responsabilidad.
