import numpy as np
import cv2

JANELA = 3
GAMMA = 1.5
DESVIO_RUIDO = 5
QUALIDADE_JPEG = 30


def adicionar_ruido_gaussiano(img, media=0, desvio_padrao=5):
    ruido = np.random.normal(media, desvio_padrao, img.shape)
    img_ruidosa = img.astype(np.float32) + ruido
    return np.clip(img_ruidosa, 0, 255).astype(np.uint8)


def simular_compressao_jpeg(img, qualidade=30):
    encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), qualidade]
    _, buffer = cv2.imencode('.jpg', img, encode_param)
    img_descomprimida = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
    return img_descomprimida


def processar_imagem(img):
    img_float = img.astype(np.float32) / 255.0
    img_gamma = np.power(img_float, GAMMA) * 255.0
    img_escurecida = np.clip(img_gamma, 0, 255).astype(np.uint8)
    blur = cv2.blur(img_escurecida, (JANELA, JANELA))
    ruido = adicionar_ruido_gaussiano(blur, desvio_padrao=DESVIO_RUIDO)
    comp = simular_compressao_jpeg(ruido, qualidade=QUALIDADE_JPEG)
    return comp
