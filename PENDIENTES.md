# Pendientes para revisar

## Búsqueda combinada de Fotos: ¿achicar el universo con lo rápido primero?

**Cómo funciona hoy** (`filter_files`, `tele_cec/apps/photos.py`):
- Personas, viaje, fechas y lugar se calculan cada uno sobre toda la carpeta, y después se cruzan los resultados.
- Solo el texto (rclip) busca entre lo que ya pasó lo demás.

**Qué mirar:** cada búsqueda combinada deja una línea en el registro con cuánto tardó cada paso y cuántas fotos dio:

```
journalctl --user -u tele-cec | grep "Filtro:"
```

Ejemplo:

```
Filtro: personas 0.62 s (812) [sin nadie más 0.48 s] · fechas 0.01 s (5230) · cruzar 0.00 s · texto 1.10 s (entre 140) · total 1.75 s (quedan 37)
```

**Cómo decidir:**
- Si personas o lugar se llevan buena parte del total, conviene pasarles lo que ya dejaron las fechas o el viaje (los más baratos), en vez de recorrer toda la carpeta.
- Si el tiempo grande es el de texto, ya trabaja con el universo achicado: no hay cascada que agregar.
- Fechas y viaje usan índices ya armados: casi instantáneos, no ganan nada.

## «Sin nadie más»: es más pesado que el filtro de personas común

**Por qué:** `_files_with_others` (`tele_cec/apps/faces.py`) recorre **todas** las caras de la base para encontrar las fotos con alguna otra cara. Después trae las rutas de todas esas fotos, que son casi todas las que tienen caras. El filtro común solo consulta las caras de las personas elegidas, con índice.

**Medido en una base de prueba** (40.000 archivos, 120.000 caras, en la máquina de desarrollo; en la Pi, varias veces más lento):

| Filtro | Tiempo |
|---|---|
| Común (1 o 2 personas) | 7–13 ms |
| Con «sin nadie más» | ~85 ms |

Es unas 7–10 veces más.

**Mejora posible, si en el registro se nota:** revisar solo las caras de las fotos que ya pasaron el filtro de personas, que suelen ser pocas:

```sql
SELECT ... FROM caras WHERE archivo IN (candidatas)
```

Para eso, `files_with` tiene que guardar los ids de archivo, no solo las rutas. Así ya no se recorre toda la base ni se traen las rutas de casi todas las fotos.
