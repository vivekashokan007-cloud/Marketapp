package com.marketradar.app

import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class RecentLinesTest {
    @get:Rule val temp = TemporaryFolder()
    private fun read(text: String, limit: Int = 10, bytes: Long = 1_000_000) = temp.newFile().let { it.writeText(text);RecentLines.read(it,limit,bytes) }
    @Test fun newestFirstWithAndWithoutTrailingNewline(){assertEquals(listOf("third","second"),read("first\nsecond\nthird\n",2));assertEquals(listOf("third","second"),read("first\nsecond\nthird",2))}
    @Test fun preservesUtf8AcrossBlockBoundaries(){val line="നമസ്കാരം ₹ market ".repeat(1000);assertEquals(listOf(line,"older"),read("older\n$line\n"))}
    @Test fun skipsBlankLines(){assertEquals(listOf("b","a"),read("\na\n\nb\n\n"))}
    @Test fun byteBudgetReturnsAtLeastOneWholeLine(){assertEquals(listOf("long row"),read("old\nlong row\n",10,2))}
    @Test fun emptyAndMissing(){assertEquals(emptyList<String>(),read(""));assertEquals(emptyList<String>(),RecentLines.read(java.io.File(temp.root,"missing"),3,4))}
    @Test fun largeTailHasCorrectOrdering(){val text=(1..20000).joinToString("\n");assertEquals(listOf("20000","19999","19998"),read(text,3))}
}
