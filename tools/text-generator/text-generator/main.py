import csv
from enum import Enum

class LANGS(Enum):
    JPN = 0
    ENG = 1
    SPA

filename = "text.csv"  # File name
fields = []  # Column names
rows = []    # Data rows

mainDict = {}    

def loadCSV():
    with open("text.csv", newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        for row in reader:
            if(row["Text Section"] not in mainDict):
                mainDict[row["Text Section"]] = {}
                
            mainDict[row["Text Section"]][row["Text Key"]] = {}
            currSection = mainDict[row["Text Section"]][row["Text Key"]]
            
            for ()
            currSection["ENG"] = {}


    
    
def main():
    loadCSV()
    print(mainDict)

if __name__ == "__main__":
    main()
    