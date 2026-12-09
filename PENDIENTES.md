# Pendientes para revisar

## Búsqueda combinada de Fotos: tiempos

Cada búsqueda combinada deja una línea en el registro con cuánto tardó cada paso y cuántas fotos dio:

```
journalctl --user -u tele-cec | grep "Filtro:"
```

Ejemplo:

```
Filtro: personas 0.62 s (812) [sin nadie más 0.48 s] · lugar 0.01 s (37) · cruzar 0.00 s · total 0.65 s (quedan 37)
```

**Medido en la Pi (diciembre de 2026), con unas 56.000 fotos y 92.000 caras, y lo que se hizo:**

- **Ordenar la lista** de la carpeta tardaba ~0,3 s y se repetía en cada paso (personas, lugar…). Ahora queda en
  memoria mientras el archivo de la lista no cambie (`mode_files`).
- **«Sin nadie más»** tardaba ~1 s porque recorría todas las caras de la base. Ahora mira solo las caras de las
  fotos que ya pasaron el filtro de personas, y de todos los cuadros de esos videos (`_files_with_others`).
- **El lugar** recorría toda la carpeta (~0,5 s). Ahora busca solo entre lo que dejaron personas, viaje y fechas.
- **La misma búsqueda dos veces seguidas**: en la TV, primero para contar fotos y videos («¿Qué ver?») y después
  al abrir; con texto, antes del cartel y al abrir. Ahora el resultado queda guardado 2 minutos, mientras no
  cambien la lista ni las caras (`filter_files`; en el registro: «Filtro: el mismo de recién»).
- **El texto**: la búsqueda en sí tarda ~1,5 s. Las de más de un minuto eran el buscador cargándose; en el celular
  ahora se carga al abrir «Buscar y filtrar».

**Qué queda por mirar:**
- El filtro de personas (sin «sin nadie más») tarda ~0,7 s con dos personas. Buena parte puede ser `guesses()`
  (las caras sin nombre parecidas). Medir en la Pi antes de tocarlo.
