import Text.Printf
import Text.Read (readMaybe)

-- Convertir grados a radianes
rad :: Double -> Double
rad x = x * pi / 180

-- Funcion pura: formula de Haversine (distancia en km)
distancia :: Double -> Double
          -> Double -> Double -> Double
distancia lat1 lon1 lat2 lon2 =
    6371 * 2 * asin (sqrt (max 0 (min 1 a)))
    where
        a = sin (rad (lat2-lat1) / 2) ** 2
          + cos (rad lat1) * cos (rad lat2)
          * sin (rad (lon2-lon1) / 2) ** 2

-- Aplicacion parcial: fijar el punto de referencia (region del usuario)
distanciaDesde :: Double -> Double -> Double -> Double -> Double
distanciaDesde = distancia

-- Procesa una linea "lat lon" respecto al punto de referencia
procesar :: Double -> Double -> String -> String
procesar refLat refLon linea =
    case traverse readMaybe (words linea) of
        Just [lat, lon] -> printf "%.2f" (distanciaDesde refLat refLon lat lon)
        _ -> "ERROR"

-- Primera linea: punto de referencia "lat lon"
-- Las siguientes lineas: puntos a medir
main :: IO ()
main = do
    entrada <- getContents
    case lines entrada of
        (ref : puntos) ->
            case traverse readMaybe (words ref) of
                Just [refLat, refLon] ->
                    putStr . unlines . map (procesar refLat refLon) $ puntos
                _ -> putStr "ERROR\n"
        [] -> return ()
