import TonosList from './TonosList';
import { TONOS_HEADING, TONOS_INTRO } from './tonosIntro';


const Tonos = () => {

    return (
        <section className="tonos">
            <header className="main">
                <h1>{TONOS_HEADING}</h1>
            </header>
            {TONOS_INTRO.map((paragraph) => <p key={paragraph} className="tonos-intro">{paragraph}</p>)}
            <TonosList />
        </section>
    )
}


export default Tonos;
