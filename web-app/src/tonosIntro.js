// Heading and presentation of the tono list. Shared by the app and by prerender.mjs (plain JS
// so that node can import it without a build step), so that the page says the same with and
// without JavaScript.

export const TONOS_HEADING = "Tonos del Cancionero de Miranda"

export const TONOS_INTRO = [
    "El cancionero reúne 77 tonos humanos de finales del siglo XVII, 76 en castellano y uno en "
    + "portugués. La lista sigue la numeración de esta edición e indica los autores de la música "
    + "y del texto cuando se conocen.",
    "Cada tono enlaza a su estudio, su partitura, su texto poético y los facsímiles del "
    + "manuscrito. La barra de edición muestra las fases completadas: transcripción y revisión "
    + "del texto y de la música, reconstrucción de las voces perdidas, enlace con el facsímil y "
    + "estudio introductorio.",
]
