from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.gov.br/anvisa/pt-br/centraisdeconteudo/publicacoes/produtos-para-a-saude/manuais'], 'hosts': ['www.gov.br'], 'path': '/anvisa/pt-br/centraisdeconteudo/publicacoes/produtos-para-a-saude/manuais/.+', 'title': 'guia|manual|orientaç|dispositivo|produto[s]? para|avaliação clínica', 'minimum': 3}

if __name__ == "__main__":
    raise SystemExit(main('ANVISA', SPEC))
