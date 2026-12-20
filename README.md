# wallbox-watchdog

Vigila un cargador **Wallbox Pulsar Plus** desde GitHub Actions y lo reinicia solo cuando falla.

## Cómo funciona

Cada 15 minutos el workflow `.github/workflows/watchdog.yml` corre `watchdog.py`, que:

1. Inicia sesión en la nube de Wallbox con la librería no oficial [`wallbox`](https://pypi.org/project/wallbox/)
   (la misma de Home Assistant) y lee el estado del cargador. Ante errores pasajeros de la nube (5xx, 404,
   cortes) reintenta 2 veces a los 5 y 15 segundos; un 401 o 403 no se reintenta.
2. Registra en el log el código y la descripción del estado, la potencia (y la corriente aproximada a 220 V),
   la corriente máxima, la corriente disponible por power sharing y si el auto está conectado.
3. **Actúa sólo si:**
   - el cargador está en error (códigos 14, 15 o 187, «falla del medidor»): reinicia una sola vez en 24 horas y avisa; si sigue o vuelve, sólo avisa, o
   - el auto está conectado, la carga debería estar activa y no está cargando (estado 164 «Esperando»,
     o «Cargando» con 0 kW). La primera vez que lo ve, espera 3 minutos y vuelve a leer **en la misma
     corrida**; si sigue igual, **pausa y reanuda** la carga y a los 2 minutos comprueba si volvió.
     Sólo si en la revisión siguiente sigue sin cargar, **reinicia**.
     Registra en `state.json` (`resultados`) qué paso resolvió cada vez.
4. **No reinicia** si la batería está llena (180/181), la carga está pausada (178/182), hay una carga
   programada esperando su horario (177/179), o el cargador está en cola por power sharing, Power Boost
   o Eco-Smart (183-186, 188, 189).
5. **Anti-bucle:** máximo 1 reinicio por hora y 3 en 24 horas. Si se llega a 3, deja de reiniciar,
   avisa y el workflow queda en rojo hasta que pasen las 24 horas.
6. En la revisión siguiente a un reinicio o a un intento sin reiniciar, revisa si funcionó y avisa.
7. Guarda su memoria en `state.json` (sin datos personales). Sólo se commitea cuando algo cambia y una vez
   al día, lo que además evita que GitHub pause el workflow por inactividad.

Los datos se leen de la nube de Wallbox: si el cargador pierde el WiFi, ni la lectura ni el reinicio
le llegan.

## Alertas

Por correo (Resend) y al celular (ntfy). Avisa cuando reinicia, si el reinicio funcionó (o si después el
auto sigue sin cargar, por ejemplo en pausa), con prioridad alta si hay 2 o más fallas en 24 horas, si se
alcanza el límite de reinicios, si falla el login 3 veces seguidas y si el cargador lleva más de 60 minutos
sin conexión a internet (y otra vez cuando vuelve). Cuando pausar y reanudar destraba la carga,
avisa «carga destrabada sin reiniciar» (en ntfy con prioridad baja, para que no suene de noche).

Además avisa, **sin actuar**, si la carga va a menos de la mitad de la corriente permitida durante
3 revisiones seguidas, o si la corriente máxima del cargador baja (por ejemplo, de 32 a 21 A). La misma alerta no se repite antes de 6 horas. En modo prueba llevan el prefijo «[PRUEBA]».

## Modo prueba

Mientras la variable del repo `DRY_RUN` no exista o valga `true`, sólo informa qué haría, sin reiniciar.
Para pasar a modo real: *Settings → Secrets and variables → Actions → Variables* → `DRY_RUN` = `false`.

## Secretos (Settings → Secrets and variables → Actions → Secrets)

| Secreto | Contenido |
|---|---|
| `WALLBOX_USER` | Correo de la cuenta Wallbox |
| `WALLBOX_PASSWORD` | Contraseña de Wallbox |
| `WALLBOX_CHARGER_ID` | ID del cargador (número de serie que muestra la app) |
| `RESEND_API_KEY` | Clave de API de Resend |
| `RESEND_FROM` | Opcional. Remitente, p. ej. `Wallbox <alertas@tudominio.cl>` |
| `ALERT_EMAIL` | Correo que recibe las alertas |
| `NTFY_TOPIC` | Tópico de ntfy, largo y difícil de adivinar |
| `HEALTHCHECK_URL` | Opcional. URL de ping de [healthchecks.io](https://healthchecks.io): avisa si el watchdog deja de correr |

## Cómo apagarlo

- **Pausa:** pestaña *Actions* → *Wallbox watchdog* → menú «…» → *Disable workflow*. Se reactiva igual.
- **Sólo dejar de reiniciar:** volver `DRY_RUN` a `true`.
- **Definitivo:** borrar el repositorio o el archivo del workflow.

## Ajustes opcionales

Variables de entorno que acepta `watchdog.py`: `MAX_REINICIOS_HORA` (1), `MAX_REINICIOS_DIA` (3), `MAX_REINICIOS_ERROR` (1),
`REVISIONES_SIN_CARGAR` (2), `HORAS_ENTRE_ALERTAS` (6), `FALLOS_LOGIN_ALERTA` (3),
`CODIGOS_ERROR` (`14,15,187`), `CODIGOS_SIN_CARGAR` (`164`), `VOLTAJE` (220),
`MINUTOS_SIN_CONEXION` (60), `REVISIONES_CARGA_LENTA` (3), `SEGUNDOS_PAUSA` (20),
`SEGUNDOS_CONFIRMAR` (180; con 0 vuelve a esperar a la revisión siguiente), `SEGUNDOS_VERIFICAR` (120),
`MINUTOS_ENTRE_PASOS` (10).

## Advertencia

El error **102** (relé pegado) es de hardware: si se repite, un reinicio remoto no lo arregla. Corta y repone
el automático del cargador y, si sigue, contacta al soporte de Wallbox.
