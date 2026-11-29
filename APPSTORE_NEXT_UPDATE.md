# Checklist para la Actualización v1.1 en App Store (iOS)

Este documento resume qué ya quedó activo en el servidor (sin recompilar iOS) y qué cambios de la interfaz iOS ya están listos en el código para cuando Apple apruebe la v1.0 y envíes la **v1.1**.

---

## 1. Ya activo automáticamente en la app actual (Backend / Railway)
Estos ajustes corren 100% en el servidor, por lo que **la v1.0 en revisión ya se beneficia sin compilar nada**:
- **Seguimiento de extremidades y prevención de intercambios (`LH ↔ RH`, `LF ↔ RF`)** en [pose_extractor.py](backend/pipeline/pose_extractor.py):
  - Solver Viterbi de 2.º orden con penalización explícita a rebotes en "V" en los cruces y acoplamiento diagonal en trote.
  - Margen inferior de recorte ampliado al 22% (`quality_gate.py`) + piso anatómico de hueso rígido en caña para que el marcador inferior permanezca en la pezuña/casco.
- **Calibración del dorso (lomo) y cancelación de sacudón de cámara** en [pose_extractor.py](backend/pipeline/pose_extractor.py), [kinematics_dlc.py](backend/pipeline/kinematics_dlc.py), [symmetry_engine.py](backend/pipeline/symmetry_engine.py) y [main.py](backend/main.py):
  - Se eliminó la contaminación de `tail_root` dentro de `withers_y` y el offset artificial `+3.2°`.
  - `back_rom_deg`, `frames[i].live_metrics.back_flexion_deg` y las ondas verticales de `Oscilación Vertical` (`poll_y_mm`, `croup_y_mm`) se referencian al suelo móvil (casco más bajo suavizado en 3 cuadros), cancelando sacudones verticales bruscos del teléfono y alineando la fase (`-` extensión en pleno apoyo, `+` flexión en vuelo), con `back_flexion_min_deg` y `back_flexion_max_deg` en `kinematics_summary` de forma 100% aditiva para iOS 1.0.

---

## 2. Ya listo en código para compilar en v1.1 (`appstore/`)
- **Goniómetro dorsal calibrado tipo RealHorse** en `appstore/src/product/components/AnalysisView.jsx`:
  - Reemplaza el ángulo geométrico constante de `14.9°` por el **`ROM` real del backend**.
  - Escala simétrica **`+4` a `-4`** dentro del círculo asentado sobre el lomo (`+` flexión en vuelo / `-` extensión en apoyo), con banda de barrido P5–P95 en violeta tenue y **curva dinámica sutil** cuadro a cuadro impulsada por `live_metrics.back_flexion_deg`, además de la lectura instantánea firmada (`+X.X°` / `-X.X°`).
- **Apertura post-análisis directa en `Telemetría & Video` y recarga segura desde Historial** (`appstore/src/product/App.jsx`, `appstore/src/product/components/NativeShell.jsx`, `appstore/src/product/components/AnalysisView.jsx`):
  - Al terminar un análisis o abrir una sesión del historial, abre por defecto en `Telemetría & Video` (visor con las mediciones sobre el caballo).
  - Selector superior reordenado de izquierda a derecha: **`[ Telemetría & Video | Diagnóstico IA ]`**.
  - Badge compacto **`Score/100`** en el banner del visor junto al botón **`Ver Resultados`**.
  - `<AnalysisView>` con `key` por `session_id`/`video_url`, `video.load()` al cambiar de sesión y reproducción/scrubbing de solo telemetría si el MP4 de una sesión antigua ya fue limpiado del servidor.
  - **`Gráfica de Asimetría` desplegada por defecto** (`showSymmetryBars = true`) y corrección de consistencia entre fase dominante (`Impacto` vs `Impulso`), extremidad afectada y color/altura de barras en `appstore/src/product/components/SymmetryBarCard.jsx`.
  - **Barra de estado de las 4 extremidades fija en una sola fila** (`grid-cols-4` en `AnalysisView.jsx`) para que `LF`/`RF`/`LH`/`RH` nunca salten a una segunda línea ni muevan el alto del visor al reproducir.
- **Nuevo recuadro `Diagnóstico Estimado de Cojera` (AAEP 0–5 orientativo + Impacto vs. Impulso)** en `appstore/src/product/components/LamenessEstimateCard.jsx`, `AnalysisView.jsx` y `ReportView.jsx`:
  - Muestra grado estimado **AAEP 0/5–4/5** con barra segmentada de 5 niveles, extremidad sospechosa, clasificación clínica (**De Impacto ΔYmin**, **De Impulso ΔYmax**, **Mixta** o **Equilibrada**), aviso de posible compensación en el otro tercio y comparativa visual de `Impacto` vs `Impulso`.
- **Eje X limpio y sin traslapes en `Evolución Temporal`** (`appstore/src/product/components/HorseEvolutionChart.jsx`):
  - Selección inteligente de máximo 4 etiquetas en el eje X con separación mínima horizontal (muestra hora si todas las sesiones son del mismo día o fecha corta `DD mes`), etiquetas numéricas despejadas en series densas, hit-target táctil ampliado y barra inferior de lectura al tocar/pasar el cursor.

---

## 3. Pasos al recibir la aprobación de Apple (Release v1.1)
1. **Revisar si hay otros cambios pendientes en `appstore/`** antes de compilar (`git status` en `appstore/`).
2. **Subir versión y build** en `appstore/package.json` y en Xcode (`MARKETING_VERSION` a `1.1.0`, `CURRENT_PROJECT_VERSION` +1).
3. **Compilar bundle web de Capacitor y sincronizar iOS**:
   ```bash
   cd appstore
   npm run build
   npx cap sync ios
   ```
4. **Probar en simulador / iPhone físico** cargando un video lateral y verificando:
   - Que al terminar el análisis abra directo en **Telemetría & Video** (pestaña izquierda) con la pastilla **`Score/100`** junto a **`Ver Resultados`**, con **`Gráfica de Asimetría`** y **`Diagnóstico Estimado de Cojera`** desplegados por defecto, y al tocar **`Ver Resultados`** o **`Diagnóstico IA`** pase al reporte completo.
   - Que en **Evolución Temporal** con 14+ sesiones las fechas del eje X se lean limpias sin encimarse.
   - Que el círculo dorsal muestre escala `+4` a `-4` limpia dentro del aro, `ROM` real distinto de `14.9°`, y curva moviéndose suavemente al ritmo del trote.
   - Que las 4 extremidades alternen limpiamente sin líneas cruzadas y con los marcadores sobre las pezuñas.
5. **Archivar y enviar a App Store Connect** desde `appstore/ios/App/App.xcworkspace` (`Product → Archive → Distribute App`).
6. **Notas de la versión sugeridas ("Novedades" / What's New)**:
   - *ES*: "Calibración avanzada del goniómetro dorsal con curva dinámica de flexión/extensión en tiempo real y mayor precisión en el seguimiento biomecánico de las extremidades."
   - *EN*: "Calibrated dorsal goniometer with live flexion/extension curve and enhanced biomechanical limb-tracking precision."
