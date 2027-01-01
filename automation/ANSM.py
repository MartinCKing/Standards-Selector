from AuthorityCatalogue import main

SPEC = {'urls': ['https://ansm.sante.fr/documents/reference/'], 'hosts': ['ansm.sante.fr'], 'path': '/uploads/[^?]+\\.pdf$|/documents/reference/[^?]+', 'title': 'guide|recommandation|bonnes pratiques|dispositifs médicaux|médicament|lignes directrices', 'minimum': 3}

if __name__ == "__main__":
    raise SystemExit(main('ANSM', SPEC))
